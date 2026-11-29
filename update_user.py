import os
from pathlib import Path
from supabase import create_client

# Copying load_local_env logic from main.py
def load_local_env():
    env_path = Path(__file__).with_name(".env")
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ[key] = value

load_local_env()

supabase_url = os.environ.get("SUPABASE_URL")
service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

if not supabase_url or not service_key:
    print(f"Missing credentials: URL={supabase_url}, KEY={'Yes' if service_key else 'No'}")
    exit(1)

# Normalize URL
cleaned_url = supabase_url.strip().rstrip("/")
if "/rest/v1" in cleaned_url:
    cleaned_url = cleaned_url.replace("/rest/v1", "")
    
client = create_client(cleaned_url, service_key)

user_id = "user_3Mhok1x4jiSAPMm8fkcOMIjOS3W"

print(f"Updating user {user_id} to 'pro'...")
try:
    result = client.table("profiles").update({"plan": "pro"}).eq("id", user_id).execute()
    print(f"Update result: {result}")
except Exception as e:
    print(f"Update failed: {e}")
    exit(1)

# Confirm
print("Confirming update...")
confirm = client.table("profiles").select("plan").eq("id", user_id).execute()
print(f"Confirmation: {confirm.data}")
