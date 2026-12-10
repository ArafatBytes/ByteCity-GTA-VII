# TEMPORARY STUB — replaced by the real parser. Signature is the contract.
async def compile_ruleset(ruleset: dict) -> dict:
    return {"version": ruleset.get("version"), "default": ruleset.get("default"), "rules": [], "facts": []}
