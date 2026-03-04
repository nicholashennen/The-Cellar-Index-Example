import os
import json
import time
import random
import requests
from requests.adapters import HTTPAdapter
# from google import genai
# from google.genai import types
# from google.genai.errors import ClientError

# Configuration for the AI Sidecar
# Defaulting to localhost:8001 where the FastAPI app acts as a sidecar
SIDECAR_URL = os.environ.get("AI_SIDECAR_URL", "http://127.0.0.1:8001")

# Pooled HTTP session to reuse TCP connections to the sidecar
_session = requests.Session()
_adapter = HTTPAdapter(pool_connections=10, pool_maxsize=20)
_session.mount("http://", _adapter)
_session.mount("https://", _adapter)


def _post_with_retry(url, json_payload, timeout, max_attempts=3, backoff_base=0.6):
    """POST with simple jittered backoff for transient failures."""
    last_exc = None
    for attempt in range(1, max_attempts + 1):
        start = time.perf_counter()
        try:
            resp = _session.post(url, json=json_payload, timeout=timeout)
            elapsed = time.perf_counter() - start
            print(f"Sidecar POST {url} status={resp.status_code} elapsed={elapsed:.2f}s attempt={attempt}")
            return resp
        except requests.exceptions.RequestException as exc:
            last_exc = exc
            if attempt == max_attempts:
                break
            sleep_for = backoff_base * (2 ** (attempt - 1)) + random.uniform(0, 0.25)
            time.sleep(sleep_for)
    if last_exc:
        raise last_exc
    raise RuntimeError("POST failed without exception")

def generate_deep_dive_analysis(csv_data):
    """
    Generates a deep dive analysis for the given CSV data by calling 
    the AI Sidecar (FastAPI) service.
    
    The heavy lifting (summarization, prompt engineering, Gemini API call)
    is now handled by the separate FastAPI service.
    """
    # 1. Parsing & Validation
    # Detect if csv_data is a string (JSON) or list
    if isinstance(csv_data, str):
        try:
            assets = json.loads(csv_data)
        except json.JSONDecodeError:
            return {"error": "Invalid data format (JSON parse error)"}
    else:
        assets = csv_data

    # Enrichment: Pass deterministic LWIN details to sidecar
    # We must locally import because circle imports etc.
    try:
        from .views import find_lwin_match
        for asset in assets:
            if asset.get('lwin') and asset['lwin'] not in ('N/A', '', None):
                # Lookup details by LWIN code
                details = find_lwin_match(asset['lwin'], details_only=True)
                if details:
                    asset.update(details)
    except ImportError:
        pass # If views can't be imported here for some reason

    if not assets:
        return {"error": "No assets to analyze."}

    # Clean assets to ensure JSON compliance (remove NaNs)
    def sanitize_for_json(obj):
        if isinstance(obj, float):
            # Check for NaN, Inf, -Inf
            if obj != obj or obj == float('inf') or obj == float('-inf'):
                return 0.0
            return obj
        elif isinstance(obj, dict):
            return {k: sanitize_for_json(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [sanitize_for_json(v) for v in obj]
        return obj
    
    assets = sanitize_for_json(assets)

    # Cap payload size defensively to reduce latency/token use
    MAX_ASSETS = 150
    if len(assets) > MAX_ASSETS:
        print(f"Truncating assets from {len(assets)} to top {MAX_ASSETS} for analysis payload")
        assets = assets[:MAX_ASSETS]

    # Ensure schema compliance types for Sidecar
    cleaned_assets = []
    for asset in assets:
        if isinstance(asset, dict):
            # Enforce required string 'name'
            if 'name' not in asset or not isinstance(asset['name'], str) or not asset['name'].strip():
                asset['name'] = f"Item {len(cleaned_assets)+1}"
            
            # Coerce numeric fields
            def safe_float(v, default=0.0):
                try:
                    if v is None or v == "": return default
                    return float(v)
                except (ValueError, TypeError):
                    return default

            def safe_int(v, default=1):
                try:
                    if v is None or v == "": return default
                    return int(float(v))
                except (ValueError, TypeError):
                    return default

            asset['marketValue'] = safe_float(asset.get('marketValue'), 0.0)
            asset['unitPrice'] = safe_float(asset.get('unitPrice'), 0.0)
            asset['unitSize'] = safe_int(asset.get('unitSize'), 1)
            
            cleaned_assets.append(asset)
    
    assets = cleaned_assets

    # 2. Call Sidecar
    print(f"Delegating analysis of {len(assets)} assets to AI Sidecar at {SIDECAR_URL}...")
    try:
        response = _post_with_retry(
            f"{SIDECAR_URL}/analyze",
            json_payload={"assets": assets},
            timeout=120,
            max_attempts=3,
            backoff_base=0.8
        )
        
        if response.status_code == 200:
            result = response.json()
            # Debug: Check for Deep Dive Analysis field
            if 'deepDiveAnalysis' not in result:
                print("WARNING: 'deepDiveAnalysis' missing from API response keys:", result.keys())
            else:
                print(f"DEBUG: 'deepDiveAnalysis' found. Length: {len(result['deepDiveAnalysis'])}")
            return result
        elif response.status_code == 422:
             try:
                 detail = response.json()
             except Exception:
                 detail = response.text
             print(f"Validation Error from Sidecar: {detail}")
             # Surface the first validation detail (if present) to help debugging
             if isinstance(detail, dict) and "detail" in detail:
                 return {"error": f"Invalid data format sent to AI service: {detail['detail']}"}
             return {"error": f"Invalid data format sent to AI service: {detail}"}
        else:
            error_detail = response.text
            try:
                error_json = response.json()
                if "detail" in error_json:
                    error_detail = error_json["detail"]
            except:
                pass
            return {"error": f"AI Service Error: {error_detail}"}
            
    except requests.exceptions.RequestException as e:
        print(f"Error connecting to AI Sidecar: {e}")
        return {"error": f"AI Service Unavailable: {str(e)}. Please ensure the FastAPI sidecar is running."}

def map_csv_headers(headers):
    """
    Requests the AI sidecar to map arbitrary CSV headers to standard fields.
    """
    try:
        response = _post_with_retry(
            f"{SIDECAR_URL}/map-headers",
            json_payload={"headers": headers},
            timeout=10,
            max_attempts=2,
            backoff_base=0.3
        )
        if response.status_code == 200:
            return response.json().get('mapping', {})
        return {}
    except Exception as e:
        print(f"Header mapping request failed: {e}")
        return {}

# Legacy code commented out below for reference
# api_key = os.environ.get("GEMINI_API_KEY")
# client = genai.Client(api_key=api_key) if api_key else None

