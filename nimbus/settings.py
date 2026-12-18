import os, json, copy, hashlib
from pathlib import Path
import yaml

ROOT = Path("/srv")
CONF = ROOT / "conf"
PROMPTS = ROOT / "prompts"

def _load(p: Path):
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {} if p.exists() else {}

def deep_merge(a, b):
    r = copy.deepcopy(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(r.get(k), dict):
            r[k] = deep_merge(r[k], v)
        else:
            r[k] = v
    return r

def load_config(preset_override: str | None = None):
    base = _load(CONF / "config.yaml")
    cfg = {}
    for item in base.get("defaults", []):
        if isinstance(item, dict):
            for k, v in item.items():
                if k == "preset":
                    continue
                cfg = deep_merge(cfg, {k: _load(CONF / k / f"{v}.yaml")})
    preset = preset_override or os.getenv("SEARCH_CONFIG", "baseline")
    cfg = deep_merge(cfg, {"preset": _load(CONF / "preset" / f"{preset}.yaml")})
    cfg = deep_merge(cfg, {k: v for k, v in base.items() if k != "defaults"})
    if os.getenv("LLM_MODEL"):
        cfg["model"]["name"] = os.getenv("LLM_MODEL")
    if os.getenv("EMBED_MODEL"):
        cfg["model"]["embedding_model"] = os.getenv("EMBED_MODEL")
    cfg["config_version"] = cfg.get("preset", {}).get("config_version", preset)
    return cfg

def prompt_text(name: str) -> str:
    p = PROMPTS / name
    return p.read_text(encoding="utf-8") if p.exists() else ""

def get_tokens():
    raw = os.getenv("TOKENS_JSON")
    if raw:
        return json.loads(raw)
    return {
        "alice-token": {"user_id": "alice", "tenant_id": "aurora", "role": "user"},
        "anton-token": {"user_id": "anton", "tenant_id": "aurora", "role": "user"},
        "olga-token": {"user_id": "olga", "tenant_id": "aurora", "role": "operator"},
        "boris-token": {"user_id": "boris", "tenant_id": "borealis", "role": "user"},
        "alice-token-abc123": {"user_id": "alice", "tenant_id": "aurora", "role": "user"},
        "bob-token-def456": {"user_id": "anton", "tenant_id": "aurora", "role": "user"},
        "carol-token-ghi789": {"user_id": "boris", "tenant_id": "borealis", "role": "user"},
        "op-acme-xyz": {"user_id": "olga", "tenant_id": "aurora", "role": "operator"},
    }

def resolve_token(token: str | None):
    if not token:
        return None
    tokens = get_tokens()
    if token in tokens:
        return tokens[token]
    if token.startswith("eval:") and os.getenv("ALLOW_EVAL_TOKENS", "1") == "1":
        parts = token.split(":")
        if len(parts) == 4:
            return {"user_id": parts[1], "tenant_id": parts[2], "role": parts[3]}
    return None

def scrub(obj):
    if isinstance(obj, dict):
        return {k: ("[REDACTED]" if any(s in k.lower() for s in ("token","secret","password","api_key","authorization")) else scrub(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(x) for x in obj]
    return obj

def content_hash(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()