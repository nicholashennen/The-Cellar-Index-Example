import os
import json
import time
from typing import List, Dict, Any, Optional, Union
from fastapi import FastAPI, HTTPException, Body
from pydantic import BaseModel, Field, field_validator
from google import genai
from google.genai import types
from google.genai.errors import ClientError, ServerError, APIError
from dotenv import load_dotenv

# Load environment variables (if .env is present)
load_dotenv()

app = FastAPI(title="The Cellar Index AI Service")

# Initialize Gemini API
api_key = os.environ.get("GEMINI_API_KEY")
client = genai.Client(api_key=api_key) if api_key else None

class Asset(BaseModel):
    name: str = Field("Unknown Asset", description="Name of the asset")
    marketValue: float = Field(0.0, description="Market value per unit")
    unitSize: int = Field(1, description="Number of units")
    unitPrice: float = Field(0.0, description="Cost basis per unit")
    region: Optional[str] = Field("Unknown", description="Region of origin")
    lwin: Optional[str] = Field(None, description="Liv-ex Wine ID")
    lwinCountry: Optional[str] = Field(None, description="Country from LWIN DB")
    lwinRegion: Optional[str] = Field(None, description="Region from LWIN DB")
    lwinSubRegion: Optional[str] = Field(None, description="Sub-Region from LWIN DB")
    # Allow extra fields
    model_config = {"extra": "allow"}

    @field_validator("name", mode="before")
    @classmethod
    def ensure_name(cls, v):
        if v is None or (isinstance(v, str) and not v.strip()):
            return "Unknown Asset"
        return str(v)

    @field_validator("region", mode="before")
    @classmethod
    def ensure_region(cls, v):
        if v is None or (isinstance(v, str) and not v.strip()):
            return "Unknown"
        return str(v)

    @field_validator("marketValue", "unitPrice", mode="before")
    @classmethod
    def coerce_float(cls, v):
        if v in (None, "", "nan", "NaN"):
            return 0.0
        try:
            return float(str(v).replace(",", "").replace("$", ""))
        except Exception:
            return 0.0

    @field_validator("unitSize", mode="before")
    @classmethod
    def coerce_int(cls, v):
        if v in (None, "", "nan", "NaN"):
            return 1
        try:
            return int(float(str(v).replace(",", "").replace("$", "")))
        except Exception:
            return 1

    @staticmethod
    def _coerce_optional_str(v):
        if v in (None, "", "nan", "NaN", "N/A", "None", float("inf"), float("-inf")):
            return None
        try:
            # Handle values like 0.0 coming from spreadsheets
            return str(v).strip()
        except Exception:
            return None

    @field_validator("lwinCountry", "lwinRegion", "lwinSubRegion", mode="before")
    @classmethod
    def coerce_region_fields(cls, v):
        return cls._coerce_optional_str(v)


class AnalysisRequest(BaseModel):
    assets: List[Asset] = Field(default_factory=list, description="List of assets to analyze")

    @field_validator("assets", mode="before")
    @classmethod
    def coerce_assets(cls, v):
        if v is None:
            return []

        # Accept JSON string payloads as well as lists
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except json.JSONDecodeError:
                raise ValueError("assets must be a JSON array or object")

        # Accept dict payloads keyed by index or a single asset object
        if isinstance(v, dict):
            if v and all(isinstance(val, dict) for val in v.values()):
                v = list(v.values())
            else:
                v = [v]

        if not isinstance(v, list):
            raise ValueError("assets must be a list")

        return v


def _ensure_response_defaults(data: Dict[str, Any]) -> Dict[str, Any]:
    """Fill required keys with safe defaults to prevent downstream key errors."""
    data.setdefault("deepDiveSections", {
        "executiveSummary": "",
        "assetAllocation": "",
        "performanceRisk": "",
        "futureOutlook": ""
    })

    data.setdefault("assetAllocation", {
        "categorySplit": [],
        "regionalWeighting": [],
        "producerConcentration": {}
    })

    data.setdefault("performanceMetrics", {
        "costBasis": 0,
        "currentFMV": 0,
        "totalGrowthPercentage": 0,
        "topPerformers": [],
        "bottomPerformers": []
    })

    data.setdefault("maturationAnalysis", {
        "drinkingSellingWindow": [],
        "vintageDistribution": [],
        "assetDetails": [],
        "averageAgeOfHoldings": 0,
        "cellarMaturity": ""
    })

    data.setdefault("marketLiquidity", {
        "exitStrategyRating": 0,
        "volatilityIndex": 0,
        "liquiditySummary": ""
    })

    data.setdefault("provenanceInsights", [])
    data.setdefault("storageRisk", {
        "estimatedAngelsShare": 0,
        "insuranceRecommendation": 0
    })
    return data

class HeaderMappingRequest(BaseModel):
    headers: List[str]

class HeaderMappingResponse(BaseModel):
    mapping: Dict[str, str]

@app.get("/")
def read_root():
    return {"status": "ok", "service": "Cellar Index AI Sidecar"}

@app.post("/map-headers", response_model=HeaderMappingResponse)
def map_headers(request: HeaderMappingRequest):
    """
    Given a list of CSV column headers, map them to standard fields.
    """
    if not client:
        # Fallback to simple matching if no API key
        return {"mapping": {}}

    prompt = f"""
    You are an expert data engineer specializing in wine and whiskey investment portfolios.
    Given a list of CSV column headers from a user's upload, map them to our internal standard schema.
    
    Standard Schema Fields:
    - 'name': The name of the wine, whiskey, or asset (e.g., "Château Margaux", "Pappy Van Winkle").
    - 'vintage': The year of production or "NV" for non-vintage.
    - 'region': Geographic origin (e.g., "Bordeaux", "Kentucky").
    - 'tradeId': Unique transaction or trade identifier.
    - 'purchaseDate': When the asset was acquired.
    - 'sellDate': When the asset was sold (if applicable).
    - 'unitPrice': Total purchase cost/price for this line item.
    - 'sellPrice': Actual sale price (for exited units).
    - 'marketValue': Total current market value for this line item.
    - 'unitSize': Quantity/Number of bottles/units.
    - 'volume': Size per unit (e.g., "750ml", "1.5L", "53 gal").

    User's CSV Headers: {request.headers}

    Return a JSON mapping where the keys are the USER'S HEADERS and the values are the matching STANDARD FIELDS.
    Only include mappings you are extremely confident in.
    
    Example Return:
    {{
        "Wine Column": "name",
        "Year": "vintage",
        "Cost": "unitPrice"
    }}
    """
    
    try:
        response = client.models.generate_content(
            model='gemini-1.5-flash',
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.0
            )
        )
        mapping = json.loads(response.text)
        return {"mapping": mapping}
    except Exception as e:
        print(f"Header mapping failed: {e}")
        return {"mapping": {}}

@app.post("/analyze")
def generate_deep_dive_analysis(request: AnalysisRequest = Body(...)):
    """
    Generates a deep dive analysis for the given portfolio data using Gemini.
    """
    if not client:
        raise HTTPException(status_code=500, detail="Gemini API Key missing. Please configure GEMINI_API_KEY.")

    assets_data = [asset.model_dump() for asset in request.assets]
    
    try:
        if not assets_data:
            return {"error": "No assets to analyze."}

        # Calculate logical summaries to reduce token usage
        total_items = len(assets_data)
        # Fix: views.py sends 'marketValue' as LINE TOTAL. Do not multiply by unitSize again.
        total_value = sum(float(a.get('marketValue', 0)) for a in assets_data)
        
        # Sort by value to prize the most significant assets
        sorted_assets = sorted(assets_data, key=lambda x: float(x.get('marketValue', 0)), reverse=True)
        
        # Take top 50 assets for detailed analysis
        top_assets = sorted_assets[:50]
        
        # Regional breakdown
        regions = {}
        for a in assets_data:
            r = a.get('region', 'Unknown')
            val = float(a.get('marketValue', 0)) # Line Total
            regions[r] = regions.get(r, 0) + val
            
        top_regions = sorted(regions.items(), key=lambda x: x[1], reverse=True)[:5]
        
        # Calculate Top Gainers
        def calculate_gain_pct(asset):
            cost = float(asset.get('unitPrice', 0))
            if cost <= 0: return 0
            val = float(asset.get('marketValue', 0))
            return ((val - cost) / cost) * 100

        top_gainers = sorted(assets_data, key=calculate_gain_pct, reverse=True)[:5]
        gainers_summary = ", ".join([f"{a.get('name')} (+{calculate_gain_pct(a):.0f}%)" for a in top_gainers])
        region_summary = ", ".join([f"{r}: ${v:,.0f}" for r, v in top_regions])

        # Pre-calculate Average Age
        import datetime
        current_year = 2026 # Use fixed relative year from user context or datetime.now().year
        valid_vintages = []
        for a in assets_data:
            v_str = str(a.get('vintage', ''))
            # Extract 4 digit year if possible
            if v_str.isdigit() and len(v_str) == 4:
                valid_vintages.append(int(v_str))
        
        avg_age_val = 0.0
        if valid_vintages:
            avg_vintage = sum(valid_vintages) / len(valid_vintages)
            avg_age_val = max(0.0, current_year - avg_vintage)

        # Calculate Total Growth %
        # Fix: views.py sends 'unitPrice' as LINE TOTAL. Do not multiply by unitSize again.
        total_cost = sum(float(a.get('unitPrice', 0)) for a in assets_data)
        total_gain = total_value - total_cost
        total_growth_pct = 0.0
        if total_cost > 0:
            total_growth_pct = (total_gain / total_cost) * 100

        # --- Deterministic Category Classification ---
        # "Whiskey" keywords
        WHISKEY_KW = {
            'whiskey', 'whisky', 'bourbon', 'scotch', 'rye', 'cognac', 'armagnac', 'brandy', 
            'rum', 'tequila', 'mezcal', 'gin', 'vodka', 'spirit', 'yamazaki', 'hibiki', 
            'macallan', 'pappy', 'buffalo trace', 'springbank', 'ardbeg', 'bowmore', 
            'laphroaig', 'karuizawa', 'hanyu', 'chichibu', 'lagavulin', 'e.h. taylor',
            'blanton', 'weller', 'single malt', 'cask', 'batch', 'year old'
        }
        
        wine_val = 0.0
        whiskey_val = 0.0
        
        for a in assets_data:
            name_lower = str(a.get('name', '')).lower()
            region_lower = str(a.get('region', '')).lower()
            val = float(a.get('marketValue', 0)) # Line Total
            
            # Simple keyword matching
            is_whiskey = False
            for kw in WHISKEY_KW:
                if kw in name_lower or kw in region_lower:
                    is_whiskey = True
                    break
            
            if is_whiskey:
                whiskey_val += val
            else:
                wine_val += val

        total_cat_val = wine_val + whiskey_val
        wine_pct = (wine_val / total_cat_val * 100) if total_cat_val > 0 else 0
        whiskey_pct = (whiskey_val / total_cat_val * 100) if total_cat_val > 0 else 0

        precalc_categories = [
            {"category": "Wine", "value": wine_val, "percentage": round(wine_pct, 1)},
            {"category": "Whiskey", "value": whiskey_val, "percentage": round(whiskey_pct, 1)}
        ]

        # --- Deterministic LWIN Regional Allocation ---
        # User Requirements:
        # 1. Use LWIN Region if available.
        # 2. If LWIN unavailable, use CSV region.
        # 3. Aggregating by "Region" (e.g. Bordeaux, Burgundy, Napa).
        
        region_map = {}
        total_region_val = 0.0

        for a in assets_data:
            val = float(a.get('marketValue', 0)) # Line Total
            total_region_val += val
            
            # Deterministic Lookup Priority: LWIN > CSV
            final_region = "Unknown"
            
            # Check LWIN Region first
            if a.get('lwinRegion') and str(a.get('lwinRegion')).strip() not in ('', 'nan', 'None'):
                 final_region = str(a.get('lwinRegion')).title()
            # If no LWIN Region, check CSV Region
            elif a.get('region') and str(a.get('region')).strip() not in ('', 'nan', 'None', 'Unknown'):
                final_region = str(a.get('region')).title()
            
            region_map[final_region] = region_map.get(final_region, 0.0) + val
            
        # Convert to list & sort
        sorted_regions = sorted(region_map.items(), key=lambda x: x[1], reverse=True)
        top_regional_alloc = []
        for r_name, r_val in sorted_regions: # Take all, not just top 5, AI can filter if needed but schema allows array
            weight = (r_val / total_region_val * 100) if total_region_val > 0 else 0
            if weight > 0.5: # Filter tiny negligible regions to save tokens/noise
                top_regional_alloc.append({
                    "region": r_name,
                    "weight": round(weight, 1),
                    "value": r_val # Pass value for context if needed, though schema usually just wants weight
                })
        
        # ---------------------------------------------

        prompt_content = f"""
        Analyze this portfolio summary:
        - Total Assets: {total_items}
        - Total Value: ${total_value:,.2f}
        - Top Regions by Value: {region_summary}
        - Top Gainers (RoI): {gainers_summary}
        - Calculated Average Age of Holdings: {avg_age_val:.1f} years (Use this EXACT value for 'averageAgeOfHoldings')
        - Calculated Total Growth: {total_growth_pct:.2f}% (Use this EXACT value for 'totalGrowthPercentage')
        
        - PRE-CALCULATED ASSET ALLOCATION (Use these EXACT values for 'assetAllocation.categorySplit'):
          - Wine: ${wine_val:,.2f} ({wine_pct:.1f}%)
          - Whiskey: ${whiskey_val:,.2f} ({whiskey_pct:.1f}%)
        
        - PRE-CALCULATED REGIONAL ALLOCATION (Use these EXACT stats for 'assetAllocation.regionalWeighting'):
        {json.dumps(top_regional_alloc)}

        Detailed data for Top {len(top_assets)} Most Valuable Assets:
        {json.dumps(top_assets)}
        
        Generate a 'Portfolio Deep-Dive' report in the specified JSON format.
        Categorize all assets strictly into exactly two categories: "Wine" or "Whiskey".
        - Classify red/white/sparkling/fortified wines as "Wine".
        - Classify all spirits (Bourbon, Scotch, Rye, Cognac, Rum) as "Whiskey".
        
        For 'assetAllocation.regionalWeighting', use the PRE-CALCULATED list provided above.
        However, perform a final semantic check: 
        If an Asset Name strongly implies a different region than the LWIN lookup (e.g. "Napa" in name but LWIN said "Bordeaux"), 
        use the Region implied by the Asset Name as the source of truth, but only if the conflict is obvious. 
        Otherwise, stick to the provided pre-calculated list.
        
        Ensure the report includes a 'deepDiveSections' object with 4 distinct paragraphs:
        1. executiveSummary: Overall portfolio health and performance trends.
        2. assetAllocation: Detail the breakdown between Wine and Whiskey and the logic behind your top regional exposures.
        3. performanceRisk: Analyze the RoI of top gainers and the implications of the calculated Volatility Index (risk level) and Liquidity Rating (ease of exit).
        4. futureOutlook: Strategic recommendations for rebalancing or diversification based on the average age and category split.

        For 'maturationAnalysis.drinkingSellingWindow', categorize assets strictly into these 5 statuses:
        - "Early"
        - "Approaching Peak"
        - "At Peak"
        - "Fully Mature"
        - "Past Peak / Fading"

        For 'maturationAnalysis.assetDetails', provide a list of top 20 unsold assets with:
        - 'maturationWindow': One of the 5 statuses above.
        - 'stage': One of "Appreciating", "Peak Value", "Risk of Decline".
        CRITICAL RULE for 'stage': STRICTLY reserve "Risk of Decline" for assets that are "Past Peak / Fading" or have known specific market issues. 
        Assets that are "Early", "Approaching Peak", or "At Peak" must be labeled as "Appreciating" or "Peak Value". 
        Never label a young/early vintage (e.g. < 10 years old) as "Risk of Decline" unless there is a catastrophic specific reason.
        """

        print(f"Generating content for {len(top_assets)} top assets (from {total_items} total)...")
        
        print(f"Generating content for {len(top_assets)} top assets (from {total_items} total)...")
        
        analysis_schema = {
            "type": "OBJECT",
            "properties": {
                "deepDiveSections": {
                    "type": "OBJECT",
                    "properties": {
                        "executiveSummary": {"type": "STRING", "description": "Overall portfolio health and performance trends."},
                        "assetAllocation": {"type": "STRING", "description": "Detail the breakdown between Wine and Whiskey and the logic behind your top regional exposures."},
                        "performanceRisk": {"type": "STRING", "description": "Analyze the RoI of top gainers and the implications of the calculated Volatility Index (risk level) and Liquidity Rating (ease of exit)."},
                        "futureOutlook": {"type": "STRING", "description": "Strategic recommendations for rebalancing or diversification based on the average age and category split."}
                    },
                    "required": ["executiveSummary", "assetAllocation", "performanceRisk", "futureOutlook"]
                },
                "assetAllocation": {
                    "type": "OBJECT",
                    "properties": {
                        "categorySplit": {
                            "type": "ARRAY",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "category": {"type": "STRING"},
                                    "value": {"type": "NUMBER"},
                                    "percentage": {"type": "NUMBER"}
                                }
                            }
                        },
                        "regionalWeighting": {
                            "type": "ARRAY",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "region": {"type": "STRING"},
                                    "weight": {"type": "NUMBER"}
                                }
                            }
                        },
                        "producerConcentration": {
                            "type": "OBJECT",
                            "properties": {
                                "topProducer": {"type": "STRING"},
                                "concentrationPercentage": {"type": "NUMBER"},
                                "riskLevel": {"type": "STRING"}
                            }
                        }
                    }
                },
                "performanceMetrics": {
                    "type": "OBJECT",
                    "properties": {
                        "costBasis": {"type": "NUMBER"},
                        "currentFMV": {"type": "NUMBER"},
                        "totalGrowthPercentage": {"type": "NUMBER"},
                        "topPerformers": {
                            "type": "ARRAY",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "name": {"type": "STRING"},
                                    "growth": {"type": "NUMBER"}
                                }
                            }
                        },
                        "bottomPerformers": {
                            "type": "ARRAY",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "name": {"type": "STRING"},
                                    "growth": {"type": "NUMBER"}
                                }
                            }
                        }
                    }
                },
                "maturationAnalysis": {
                    "type": "OBJECT",
                    "properties": {
                        "drinkingSellingWindow": {
                            "type": "ARRAY",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "label": {"type": "STRING"},
                                    "count": {"type": "NUMBER"},
                                    "assets": {
                                        "type": "ARRAY",
                                        "items": {"type": "STRING"}
                                    }
                                }
                            }
                        },
                        "vintageDistribution": {
                            "type": "ARRAY",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "year": {"type": "STRING"},
                                    "count": {"type": "NUMBER"}
                                }
                            }
                        },
                        "assetDetails": {
                            "type": "ARRAY",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "name": {"type": "STRING"},
                                    "vintage": {"type": "STRING"},
                                    "tradeId": {"type": "STRING"},
                                    "maturationWindow": {"type": "STRING"},
                                    "stage": {"type": "STRING"},
                                    "status": {"type": "STRING"}
                                }
                            }
                        },
                        "averageAgeOfHoldings": {"type": "NUMBER"},
                        "cellarMaturity": {"type": "STRING"}
                    }
                },
                "marketLiquidity": {
                    "type": "OBJECT",
                    "properties": {
                        "exitStrategyRating": {"type": "NUMBER"},
                        "volatilityIndex": {"type": "NUMBER"},
                        "liquiditySummary": {"type": "STRING"}
                    }
                },
                "provenanceInsights": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "producer": {"type": "STRING"},
                            "creditRating": {"type": "STRING"},
                            "historicalSignificance": {"type": "STRING"}
                        }
                    }
                },
                "storageRisk": {
                    "type": "OBJECT",
                    "properties": {
                        "estimatedAngelsShare": {"type": "NUMBER"},
                        "insuranceRecommendation": {"type": "NUMBER"}
                    }
                }
            },
            "required": ["deepDiveSections", "assetAllocation", "performanceMetrics", "maturationAnalysis", "marketLiquidity", "provenanceInsights", "storageRisk"]
        }
        
        try:
            start_ts = time.perf_counter()
            # Try the requested Gemini 2.5 Flash model
            response = client.models.generate_content(
                model="gemini-2.5-flash-lite", 
                contents=prompt_content,
                config=types.GenerateContentConfig(
                    system_instruction="You are an expert wine and whiskey investment analyst. Generate a detailed 'Portfolio Deep-Dive' analytical report in JSON format based on the provided portfolio summary and top assets.",
                    temperature=0,
                    response_mime_type="application/json",
                    response_schema=analysis_schema
                )
            )
            print(f"Gemini 2.5 Flash lite succeeded in {time.perf_counter() - start_ts:.2f}s")
        except (ClientError, ServerError, APIError) as e:
            print(f"Gemini 2.5 Flash lite failed: {e}. Falling back to 2.5 Flash...")
            start_ts = time.perf_counter()
            # Fallback to 2.5 Flash
            response = client.models.generate_content(
                model="gemini-2.5-flash", 
                contents=prompt_content,
                config=types.GenerateContentConfig(
                    system_instruction="You are an expert wine and whiskey investment analyst. Generate a detailed 'Portfolio Deep-Dive' analytical report in JSON format based on the provided portfolio summary and top assets.",
                    temperature=0,
                    response_mime_type="application/json",
                    response_schema=analysis_schema
                )
            )
            print(f"Gemini 2.5 Flash fallback succeeded in {time.perf_counter() - start_ts:.2f}s")

        if not response.text:
             raise HTTPException(status_code=500, detail="The AI model returned an empty response.")
             
        # Clean response
        clean_text = response.text.strip()
        if clean_text.startswith("```json"):
            clean_text = clean_text[7:]
        if clean_text.startswith("```"):
            clean_text = clean_text[3:] 
        if clean_text.endswith("```"):
            clean_text = clean_text[:-3]
            
        try:
            data = json.loads(clean_text)
        except json.JSONDecodeError as e:
            raise HTTPException(status_code=500, detail=f"AI returned invalid JSON: {str(e)}")

        data = _ensure_response_defaults(data)
        
        # Post-processing: Reconstruct deepDiveAnalysis string from sections
        sections = data.get("deepDiveSections", {})
        mandatory_paragraph = "The 'Stage' estimates for assets provide crucial insights into their current market position. 'Appreciating' assets are those expected to continue growing in value, making them ideal for holding. 'Peak Value' assets are at their current market zenith, suggesting that a strategic sale might be opportune to lock in gains or mitigate potential future declines. Assets categorized under 'Risk of Decline' are those whose market value is likely to decrease, necessitating urgent consideration for liquidation to prevent further losses. Understanding these stages is critical for timely portfolio adjustments and maximizing returns."
        
        paragraphs = [
            sections.get("executiveSummary", ""),
            sections.get("assetAllocation", ""),
            sections.get("performanceRisk", ""),
            mandatory_paragraph,
            sections.get("futureOutlook", "")
        ]
        
        data["deepDiveAnalysis"] = "\n\n".join([p for p in paragraphs if p])
        
        return data

    except (ClientError, ServerError, APIError) as e:
        error_msg = str(e)
        status_code = 429 if "429" in error_msg or "RESOURCE_EXHAUSTED" in error_msg else 500
        print(f"Gemini API Error: {error_msg}")
        raise HTTPException(status_code=status_code, detail=f"Gemini API Error: {error_msg}")
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Analysis Generation Failed: {str(e)}")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
