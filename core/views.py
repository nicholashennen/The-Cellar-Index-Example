import csv
import io
import json
import os
import pandas as pd
from rapidfuzz import process, fuzz
from django.shortcuts import render, redirect
from django.contrib import messages
from django.contrib.auth import login as auth_login
from .forms import CustomUserCreationForm
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.conf import settings
from django.http import StreamingHttpResponse
from .gemini import generate_deep_dive_analysis, map_csv_headers

from collections import defaultdict
import math
import uuid
import time

# Global cache for LWIN DB
LWIN_DF = None
LWIN_DICT = None
LWIN_NAME_MAP = {}
LWIN_CHOICES = []
LWIN_NAME_CACHE = {}

# Temporary in-memory stash for upload results (until session can be updated)
UPLOAD_STASH = {}
HEADERS_CACHE = {}
HEADERS_CACHE_TTL = 600  # seconds

def get_lwin_df():
    global LWIN_DF
    global LWIN_DICT
    global LWIN_NAME_MAP
    global LWIN_CHOICES
    global LWIN_NAME_CACHE
    
    if LWIN_DF is None:
        try:
            # Construct path relative to this file
            import os
            current_dir = os.path.dirname(os.path.abspath(__file__))
            db_path = os.path.join(current_dir, 'LWINdatabase.xlsx')
            
            if os.path.exists(db_path):
                print(f"Loading LWIN database from {db_path}...")
                # Only load LWIN and DISPLAY_NAME for matching
                df = pd.read_excel(db_path)
                # Ensure columns exist (case-insensitive check or just standard)
                # User says: LWIN, DISPLAY_NAME are headers
                # Also loading COUNTRY, REGION, SUB_REGION for Deep Dive
                required_cols = ['LWIN', 'DISPLAY_NAME', 'COUNTRY', 'REGION', 'SUB_REGION']
                
                # Check if all exist
                if all(col in df.columns for col in required_cols):
                    LWIN_DF = df[required_cols].astype(str)
                    print(f"Loaded {len(LWIN_DF)} LWIN records with region data.")
                    
                    # Create dictionary for O(1) lookups
                    # Clean/Trim LWIN codes just in case
                    LWIN_DF['LWIN'] = LWIN_DF['LWIN'].str.strip()
                    LWIN_DICT = LWIN_DF.set_index('LWIN').to_dict('index')
                    names = LWIN_DF['DISPLAY_NAME'].astype(str).str.strip()
                    codes = LWIN_DF['LWIN'].astype(str).str.strip()
                    LWIN_NAME_MAP = {name.lower(): code for name, code in zip(names, codes) if name}
                    LWIN_CHOICES = [name.lower() for name in names if name]
                    LWIN_NAME_CACHE = {}
                    print("Initialized LWIN dictionary cache.")
                else:
                    print(f"LWIN database missing required columns. Found: {df.columns.tolist()}")
            else:
                print(f"LWIN database not found at {db_path}")
        except Exception as e:
            print(f"Error loading LWIN database: {e}")
            import traceback
            traceback.print_exc()
    return LWIN_DF

def find_lwin_match(asset_name, details_only=False):
    global LWIN_DICT, LWIN_NAME_MAP, LWIN_CHOICES, LWIN_NAME_CACHE
    df = get_lwin_df()
    if df is None:
        if details_only:
            return {}
        return 'N/A'
    
    if details_only: # asset_name is the LWIN code here
        if not asset_name:
            return {}
        
        # Optimized Dictionary Lookup (O(1))
        # This replaces the slow pandas filtering: df[df['LWIN'] == ...]
        global LWIN_DICT
        if LWIN_DICT:
            code = str(asset_name).strip()
            row = LWIN_DICT.get(code)
            if row:
                return {
                    'lwinCountry': row.get('COUNTRY', ''),
                    'lwinRegion': row.get('REGION', ''),
                    'lwinSubRegion': row.get('SUB_REGION', '')
                }
            return {}
        
        # Fallback (shouldn't be hit if LWIN_DICT builds correctly)
        try:
            # Cast to str to be safe
            match = df[df['LWIN'].astype(str) == str(asset_name)]
            if not match.empty:
                row = match.iloc[0]
                return {
                    'lwinCountry': row['COUNTRY'] if pd.notna(row['COUNTRY']) else '',
                    'lwinRegion': row['REGION'] if pd.notna(row['REGION']) else '',
                    'lwinSubRegion': row['SUB_REGION'] if pd.notna(row['SUB_REGION']) else ''
                }
        except Exception as e:
            # print(f"Error looking up LWIN details for {asset_name}: {e}")
            pass
        return {}
    
    # Regular matching (First Arg is Name)
    if not asset_name:
        return 'N/A'
    
    name_clean = str(asset_name).strip()
    if not name_clean:
        return 'N/A'

    name_key = name_clean.lower()

    cached = LWIN_NAME_CACHE.get(name_key)
    if cached is not None:
        return cached

    if LWIN_NAME_MAP:
        exact = LWIN_NAME_MAP.get(name_key)
        if exact:
            LWIN_NAME_CACHE[name_key] = exact
            return exact
    
    choices = LWIN_CHOICES if LWIN_CHOICES else df['DISPLAY_NAME'].tolist()

    result = process.extractOne(name_clean, choices, scorer=fuzz.token_sort_ratio, score_cutoff=85)

    if result:
        matched_name, score, index = result
        lwin_code = LWIN_NAME_MAP.get(matched_name.lower()) if LWIN_NAME_MAP else None
        if lwin_code:
            LWIN_NAME_CACHE[name_key] = lwin_code
            return lwin_code
        if index is not None and 0 <= index < len(df):
            lwin_code = df.iloc[index]['LWIN']
            LWIN_NAME_CACHE[name_key] = lwin_code
            return lwin_code

    LWIN_NAME_CACHE[name_key] = 'N/A'
    return 'N/A'

def get_normalized_region(asset):
    """
    Standardizes region name from asset data.
    Prioritizes LWIN data if available, otherwise falls back to user input.
    """
    # 1. Try LWIN lookup if not already present
    lwin_region = asset.get('lwinRegion')
    
    # If missing, try to find it via LWIN code available in the asset
    if not lwin_region and asset.get('lwin') and str(asset['lwin']).lower() not in ('n/a', 'none', ''):
        try:
             # Ensure find_lwin_match is available (defined earlier in file)
             details = find_lwin_match(asset['lwin'], details_only=True)
             if details:
                 lwin_region = details.get('lwinRegion')
        except Exception:
            pass

    candidates = [lwin_region, asset.get('region')]
    for c in candidates:
        if c and str(c).strip().lower() not in ('none', 'n/a', 'unknown', ''):
            return str(c).strip().title()
    return 'Unknown'

def calculate_portfolio_regions(assets):
    """
    Groups assets by region and calculates statistics for each region.
    """
    if not assets:
        return []

    # Assumes marketValue is the Total Value of the holding (Line Item Total)
    total_value = sum(asset['marketValue'] for asset in assets)
    if total_value == 0:
        return []
    
    region_map = defaultdict(lambda: {'value': 0, 'count': 0, 'assets': []})
    
    for asset in assets:
        # Use extracted normalization logic
        raw_region = get_normalized_region(asset)
            
        val = asset['marketValue']
        region_map[raw_region]['value'] += val
        region_map[raw_region]['count'] += asset.get('unitSize', 1)
        region_map[raw_region]['assets'].append(asset)
        
    regions_list = []
    for name, data in region_map.items():
        pct = round((data['value'] / total_value) * 100, 1)
        
        # Simple heuristics for "stats" based on dominance
        stats = "Diverse holdings"
        if pct > 40:
            stats = "Dominant portfolio holding"
        elif pct > 15:
            stats = "Significant weighting"
        elif pct < 5:
            stats = "Niche allocation"
            
        # Regional Data Dictionary (Mock Data / Heuristics)
        # In a real app, this would come from a DB or API
        REGION_STATS = {
            "Bordeaux": {"yield": "8.5%", "vol": "High"},
            "Burgundy": {"yield": "12.0%", "vol": "Very Low"},
            "Champagne": {"yield": "7.0%", "vol": "High"},
            "Rhone": {"yield": "6.5%", "vol": "Medium"},
            "Tuscany": {"yield": "7.5%", "vol": "Medium"},
            "Piedmont": {"yield": "9.0%", "vol": "Low"},
            "Napa": {"yield": "6.0%", "vol": "Medium"},
            "Napa Valley": {"yield": "6.0%", "vol": "Medium"},
            "Sonoma": {"yield": "5.5%", "vol": "Medium"},
            "Kentucky": {"yield": "10.5%", "vol": "Medium"}, # Bourbon
            "Scotland": {"yield": "8.0%", "vol": "High"},    # Scotch
            "Yamanashi": {"yield": "15.0%", "vol": "Very Low"}, # Japanese Whisky
            "Texas": {"yield": "N/A", "vol": "Growing"},
            "California": {"yield": "5.8%", "vol": "High"},
            "Oregon": {"yield": "6.2%", "vol": "Low"},
            "Central Valley": {"yield": "5.0%", "vol": "High"}, # Chile
            "Mendoza": {"yield": "4.5%", "vol": "High"},
            "Rioja": {"yield": "5.0%", "vol": "High"},
            "Castilla Y Leon": {"yield": "6.0%", "vol": "Medium"},
        }

        # Lookup stats (partial match if needed)
        yield_val = "N/A"
        vol = "N/A"
        
        # specific lookup
        if name in REGION_STATS:
            yield_val = REGION_STATS[name]["yield"]
            vol = REGION_STATS[name]["vol"]
        else:
            # fallback fuzzy check
            for key, val in REGION_STATS.items():
                if key in name or name in key:
                    yield_val = val["yield"]
                    vol = val["vol"]
                    break
        
        regions_list.append({
            "name": name,
            "percentageOfPortfolio": pct,
            "stats": stats,
            "averageAnnualYield": yield_val,
            "productionVolume": vol,
            "totalValue": data['value'],
            "bottleCount": data['count']
        })
        
    # Sort by percentage descending
    return sorted(regions_list, key=lambda x: x['percentageOfPortfolio'], reverse=True)

def register(request):
    if request.method == 'POST':
        form = CustomUserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            auth_login(request, user)
            messages.success(request, "Registration successful. Please upload your portfolio to get started!")
            return redirect('index')
    else:
        form = CustomUserCreationForm()
    return render(request, 'registration/register.html', {'form': form})

def dashboard(request):
    # Check if portfolio data exists in session
    assets = request.session.get('portfolio_assets')
    is_guest = request.session.get('is_guest_sample', False)
    
    if not assets:
        return redirect('index')

    try:
        # If user is not authenticated and they haven't loaded sample data, redirect to login
        if not request.user.is_authenticated and not is_guest:
             return redirect('login')
        # Calculate appreciation for all assets to ensure it exists for display
        for asset in assets:
            cost = asset.get('unitPrice', 0)
            val = asset.get('marketValue', 0)

            # Fallback logic for missing values in existing session data
            if val == 0 and cost > 0:
                val = cost
                asset['marketValue'] = val
            elif cost == 0 and val > 0:
                cost = val
                asset['unitPrice'] = cost

            # Ensure gainLoss is calculated correctly with fallbacks
            asset['gainLoss'] = round(val - cost, 2)

            # If appreciation is missing or needs refresh
            if cost > 0:
                asset['appreciation'] = round(((val - cost) / cost) * 100, 1)
            else:
                asset['appreciation'] = 0
            
            # Ensure region is normalized for display (Portfolio Assets table)
            # This ensures consistency with the Regional Allocation charts
            asset['region'] = get_normalized_region(asset)

        # Re-calculate metrics from session data
        total_value = sum(a.get('marketValue', 0) for a in assets)
        total_cost = sum(a.get('unitPrice', 0) for a in assets)
        unrealized_gain = round(total_value - total_cost, 2)
        total_bottles = sum(a.get('unitSize', 1) for a in assets)

        # Generate basic projections (5% growth assumption)
        projections = []
        if total_value > 0:
            current_val = float(total_value)
            for i in range(11):
                projections.append({
                    "year": str(2024 + i),
                    "value": round(current_val)
                })
                current_val *= 1.05

        regions_data = calculate_portfolio_regions(assets)

        # Executive Summary Construction
        top_region_name = regions_data[0]['name'] if regions_data else "Global"
        top_region_pct = regions_data[0]['percentageOfPortfolio'] if regions_data else 0
        
        exec_summary = (
            f"The portfolio has been successfully ingested and analyzed, revealing a total valuation of ${total_value:,.2f} across {total_bottles} individual units. "
            f"Current market performance indicates a net unrealized position of ${unrealized_gain:,.2f}, reflecting the aggregate movement of your underlying asset base. "
            f"Geographic exposure is currently headlined by {top_region_name}, which commands {top_region_pct}% of the total portfolio allocation. "
            f"Our initial projection models, based on a conservative compounding growth rate, suggest a steady trajectory over the coming decade. "
            f"For more information, please initiate the Deep Dive Analysis below."
        )

        context = {
            'metrics': {
                'totalValue': total_value,
                'realizedGain': 0, 
                'unrealizedGain': unrealized_gain,
                'totalBottles': total_bottles
            },
            'executiveSummary': exec_summary,
            'nextSteps': ["Initiate a Portfolio Deep-Dive to gain strategic insights.", "Review the generated report findings."],
            'regions': regions_data,
            'projections': projections,
            # Simple top holdings sort by value
            'topHoldings': sorted(assets, key=lambda x: x.get('marketValue', 0), reverse=True)[:5],
            'assets': assets
        }
        return render(request, 'core/dashboard.html', context)
    except Exception as e:
        # If session data is corrupt, clear it and show home
        print(f"Error rendering dashboard: {e}")
        if 'portfolio_assets' in request.session:
            del request.session['portfolio_assets']
        return redirect('index')

def index(request):
    if request.session.get('portfolio_assets'):
        return redirect('dashboard')
    return render(request, 'core/index.html')

def legal(request):
    return render(request, 'core/legal.html')

@login_required
def clear_dashboard(request):
    if 'portfolio_assets' in request.session:
        del request.session['portfolio_assets']
    return redirect('index')


def get_cached_header_mapping(raw_headers):
    """Cache header mappings keyed by normalized header tuple to avoid repeat AI calls."""
    normalized = tuple(str(h).strip().lower() for h in raw_headers if h)
    now = time.time()
    entry = HEADERS_CACHE.get(normalized)
    if entry and now - entry['ts'] < HEADERS_CACHE_TTL:
        return entry['mapping']
    mapping = map_csv_headers(raw_headers)
    HEADERS_CACHE[normalized] = {'mapping': mapping, 'ts': now}
    return mapping

def load_sample(request):
    # Hardcoded sample data similar to the React app
    sample_assets = [
        {"name": "Château Lafite Rothschild", "vintage": "2010", "region": "Bordeaux", "unitPrice": 10000, "marketValue": 14500, "unitSize": 1, "gainLoss": 4500, "lwin": "10112472010"},
        {"name": "Pappy Van Winkle 23 Year", "vintage": "NV", "region": "Kentucky", "unitPrice": 5000, "marketValue": 12000, "unitSize": 1, "gainLoss": 7000, "lwin": "N/A"},
        {"name": "Domaine de la Romanée-Conti", "vintage": "2015", "region": "Burgundy", "unitPrice": 45000, "marketValue": 62000, "unitSize": 1, "gainLoss": 17000, "lwin": "10086202015"},
        {"name": "Sassicaia", "vintage": "2012", "region": "Tuscany", "unitPrice": 4800, "marketValue": 7200, "unitSize": 1, "gainLoss": 2400, "lwin": "10153832012"},
        {"name": "Hibiki 30 Year Old", "vintage": "NV", "region": "Yamanashi", "unitPrice": 4000, "marketValue": 10500, "unitSize": 1, "gainLoss": 6500, "lwin": "N/A"},
    ]

    # Save to session for deep dive generation
    request.session['portfolio_assets'] = sample_assets
    request.session['is_guest_sample'] = True

    return redirect('dashboard')

def generate_deep_dive(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    assets = request.session.get('portfolio_assets')
    if not assets:
        return JsonResponse({'error': 'No portfolio data found'}, status=400)

    # Convert assets to CSV-like string for the prompt
    # Using JSON string is often cleaner for LLMs than raw CSV if the data is already structured
    data_str = json.dumps(assets)
    
    result = generate_deep_dive_analysis(data_str)
    
    if result:
        return JsonResponse(result)
    else:
        return JsonResponse({'error': 'Failed to generate analysis'}, status=500)

@login_required
def finalize_upload(request):
    upload_id = request.GET.get('id')
    if upload_id and upload_id in UPLOAD_STASH:
        assets = UPLOAD_STASH.pop(upload_id)
        request.session['portfolio_assets'] = assets
        request.session.modified = True
        return redirect('index') # Dashboard view
    
    return redirect('index') # No data

@login_required
def upload_csv(request):
    if request.method == 'POST' and request.FILES.get('csv_file'):
        csv_file = request.FILES['csv_file']
        
        if not csv_file.name.endswith('.csv'):
            messages.error(request, 'Please upload a valid CSV file.')
            return redirect('index')

        # Read file into memory string first
        decoded_file = csv_file.read().decode('utf-8-sig')

        def stream_processing(decoded_file, request):
            yield """
            <!DOCTYPE html>
            <html lang="en">
            <head>
                <meta charset="UTF-8">
                <meta name="viewport" content="width=device-width, initial-scale=1.0">
                <title>Processing Portfolio | The Cellar Index</title>
                <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=Playfair+Display:wght@400;500;600;700;800&display=swap" rel="stylesheet">
                <script src="https://cdn.tailwindcss.com"></script>
                <script>
                    tailwind.config = {
                        theme: {
                            extend: {
                                fontFamily: { sans: ['Inter', 'sans-serif'], serif: ['Playfair Display', 'serif'] },
                                colors: {
                                    'vino': { bg: '#0a0a0a', card: '#141414', border: '#262626', green: '#74c69d', text: '#f5f5f5', muted: '#a3a3a3', accent: '#d4af37' }
                                }
                            }
                        }
                    }
                </script>
                <style>body { background-color: #0a0a0a; color: #f5f5f5; }</style>
            </head>
            <body class="flex flex-col items-center justify-center min-h-screen p-4">
                <div class="bg-vino-card border border-vino-border rounded-lg p-8 w-full max-w-md text-center shadow-xl">
                    <div class="mb-6">
                        <svg class="animate-spin h-12 w-12 text-vino-accent mx-auto mb-4" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24">
                            <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                            <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
                        </svg>
                        <h2 class="text-2xl font-serif font-bold text-vino-accent mb-2">Analyzing Portfolio</h2>
                        <p id="main-status" class="text-vino-muted text-sm">Matching assets against the database...</p>
                    </div>
                    
                    <div class="w-full bg-vino-border rounded-full h-2.5 mb-2 overflow-hidden">
                        <div id="progress-bar" class="bg-vino-accent h-2.5 rounded-full transition-all duration-300" style="width: 0%"></div>
                    </div>
                    <div class="flex justify-between text-xs text-vino-muted font-mono">
                        <span id="progress-text">0%</span>
                        <span id="item-count">Initializing...</span>
                    </div>
                </div>
                <style>
                    #main-status { transition: opacity 0.5s ease-in-out; }
                </style>
                <script>
                    const cycleMessages = [
                        "Matching assets against the database...",
                        "Analyzing your portfolio...",
                        "Producing your report..."
                    ];
                    let msgIndex = 0;
                    
                    // Cycle status messages every 5 seconds
                    setInterval(() => {
                        const el = document.getElementById('main-status');
                        if(!el) return;
                        
                        // Fade out
                        el.style.opacity = '0';
                        
                        setTimeout(() => {
                            msgIndex = (msgIndex + 1) % cycleMessages.length;
                            el.innerText = cycleMessages[msgIndex];
                            // Fade in
                            el.style.opacity = '1';
                        }, 500); 
                    }, 5000);

                    function updateProgress(percent, status, message) {
                        document.getElementById('progress-bar').style.width = percent + '%';
                        document.getElementById('progress-text').innerText = Math.round(percent) + '%';
                        if(status) document.getElementById('item-count').innerText = status;
                        
                        // Only let backend override message if it's the final completion step
                        if(message && percent >= 100) {
                             const el = document.getElementById('main-status');
                             el.style.opacity = '0';
                             setTimeout(() => {
                                el.innerText = message;
                                el.style.opacity = '1';
                             }, 200);
                        }
                    }
                </script>
            """

            try:
                io_string = io.StringIO(decoded_file)
                # Peek at headers first
                header_reader = csv.reader(io_string)
                raw_headers = next(header_reader, [])
                io_string.seek(0) # Reset
                
                # Consult AI for mapping (this is fast usually, but could be slow if calling API)
                # For now let's assume it's fast enough or cached
                yield "<script>updateProgress(5, 'Analyzing headers...');</script>"
                ai_mapping = get_cached_header_mapping(raw_headers)
                
                reader = csv.DictReader(io_string)
                data = list(reader)
                total_items = len(data)
                
                assets = []
                yield f"<script>updateProgress(10, 'Processing 0 / {total_items} items');</script>"

                for idx, row in enumerate(data):
                    # Basic normalization of keys (lowercase)
                    norm_row = {k.lower().strip(): v for k, v in row.items() if k}
                    
                    # Apply AI mapping if available (looking for lowercase matches)
                    mapped_data = {}
                    for user_header, target_field in ai_mapping.items():
                        val = row.get(user_header)
                        if val is not None:
                            mapped_data[target_field] = val

                    # Heuristics for columns (fallback to existing logic)
                    name = (
                        mapped_data.get('name') or
                        norm_row.get('wine name') or 
                        norm_row.get('asset name') or 
                        norm_row.get('name') or 
                        norm_row.get('wine') or 
                        'Unknown'
                    )
                    
                    vintage = (
                        mapped_data.get('vintage') or
                        norm_row.get('vintage') or 
                        norm_row.get('year') or 
                        'NV'
                    )
                    
                    region = (
                        mapped_data.get('region') or
                        norm_row.get('region') or 
                        norm_row.get('appellation') or 
                        'Unknown'
                    )
                    
                    price_str = (
                        mapped_data.get('unitPrice') or
                        norm_row.get('unitprice') or 
                        norm_row.get('purchase price') or 
                        norm_row.get('price') or 
                        norm_row.get('cost') or 
                        '0'
                    )

                    sell_price_str = (
                        mapped_data.get('sellPrice') or
                        norm_row.get('sell price') or 
                        norm_row.get('sellprice') or 
                        norm_row.get('sale price') or 
                        norm_row.get('realization price') or 
                        '0'
                    )
                    
                    value_str = (
                        mapped_data.get('marketValue') or
                        norm_row.get('marketvalue') or 
                        norm_row.get('current value') or 
                        norm_row.get('market value') or 
                        norm_row.get('value') or 
                        '0'
                    )
                    
                    qty_str = (
                        mapped_data.get('unitSize') or
                        norm_row.get('unit size') or 
                        norm_row.get('quantity') or 
                        norm_row.get('qty') or 
                        '1'
                    )
                    
                    # New Fields from CSV
                    trade_id = mapped_data.get('tradeId') or norm_row.get('tradeid') or 'N/A'
                    purchase_date_raw = mapped_data.get('purchaseDate') or norm_row.get('purchasedate') or norm_row.get('purchase date') or 'N/A'
                    sell_date_raw = mapped_data.get('sellDate') or norm_row.get('sell date') or norm_row.get('selldate') or 'N/A'
                    volume = mapped_data.get('volume') or norm_row.get('volume') or 'N/A'

                    def parse_flexible_date(date_str):
                        if not date_str or date_str == 'N/A':
                            return 'N/A'
                        
                        import pandas as pd
                        try:
                            # Use pandas for robust flexible date parsing (2/26/2023, 26-Feb-23, etc.)
                            dt = pd.to_datetime(date_str, dayfirst=False, errors='coerce')
                            if pd.isna(dt):
                                return 'N/A'
                            return dt.strftime('%Y-%m-%d')
                        except:
                            return 'N/A'

                    purchase_date = parse_flexible_date(purchase_date_raw)
                    sell_date = parse_flexible_date(sell_date_raw)
                    
                    try:
                        unit_price = float(price_str.replace('$', '').replace(',', '').strip())
                    except (ValueError, AttributeError):
                        unit_price = 0.0

                    try:
                        sell_price = float(sell_price_str.replace('$', '').replace(',', '').strip())
                    except (ValueError, AttributeError):
                        sell_price = 0.0
                        
                    try:
                        market_value = float(value_str.replace('$', '').replace(',', '').strip())
                    except (ValueError, AttributeError):
                        market_value = 0.0

                    # Reciprocal fallback: if market value is missing, use sell price (if sold) or unit price
                    if market_value == 0.0:
                        if sell_price > 0.0:
                            market_value = sell_price
                        elif unit_price > 0.0:
                            market_value = unit_price
                        
                    # If unit price is missing but we have others
                    if unit_price == 0.0 and market_value > 0.0:
                        unit_price = market_value
                        
                    try:
                        quantity = int(qty_str)
                    except ValueError:
                        quantity = 1

                    # If asset is sold (sell_price > 0 or sell_date exists), use sell_price for gain
                    # Otherwise use market_value
                    effective_exit_price = sell_price if sell_price > 0 else market_value
                    gain_loss = round(effective_exit_price - unit_price, 2)
                    
                    # Retrieve LWIN from database match
                    lwin_code = find_lwin_match(name)

                    assets.append({
                        "name": name,
                        "vintage": vintage,
                        "region": region,
                        "unitPrice": unit_price,
                        "sellPrice": sell_price,
                        "marketValue": market_value,
                        "unitSize": quantity,
                        "gainLoss": gain_loss,
                        "tradeId": trade_id,
                        "purchaseDate": purchase_date,
                        "sellDate": sell_date,
                        "volume": volume,
                        "lwin": lwin_code
                    })

                    # Update progress frequently enough to show movement
                    step_size = max(1, total_items // 50)
                    if idx % step_size == 0 or idx == total_items - 1:
                        # Map internal loop progress (10-90%)
                        percent = 10 + ((idx + 1) / total_items * 80)
                        # Padding ensures chunk is flushed to browser
                        yield f"<script>updateProgress({percent:.1f}, 'Processing {idx + 1} / {total_items}');</script>" + (" " * 1024)
                        
                        # Minimal artificial delay for small datasets so the user sees the bar move
                        if total_items < 200:
                            time.sleep(0.02)
                
                # yield "<script>updateProgress(95, 'Calculating metrics...', 'Analyzing your portfolio...');</script>"
                yield "<script>updateProgress(95, 'Calculating metrics...');</script>" + (" " * 1024)
                
                # Cannot save session during stream due to header commit.
                # Must stash and redirect.
                upload_id = str(uuid.uuid4())
                UPLOAD_STASH[upload_id] = assets

                yield f"""
                <script>
                    // updateProgress(98, 'Finalizing...', 'Producing your report...');
                    updateProgress(98, 'Finalizing...');
                    setTimeout(() => {{
                        updateProgress(100, 'Complete!', 'Redirecting...');
                        window.location.href = '/finalize-upload/?id=' + '{upload_id}'; 
                    }}, 2000);
                </script>
                </body></html>
                """

            except Exception as e:
                import traceback
                print(traceback.format_exc())
                yield f"""
                <script>
                    alert('Error processing CSV: {str(e)}');
                    window.location.href = '/';
                </script>
                </body></html>
                """

        # Start the stream
        return StreamingHttpResponse(stream_processing(decoded_file, request))
    
    return redirect('index')

