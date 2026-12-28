import os
from supabase import create_client


def client(access_token=None):
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_PUBLISHABLE_KEY")

    if not url or not key:
        raise RuntimeError("Supabase configuration is missing")

    supabase = create_client(url, key)

    if access_token:
        supabase.postgrest.auth(access_token)

    return supabase
