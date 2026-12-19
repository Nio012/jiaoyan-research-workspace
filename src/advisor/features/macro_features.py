def macro_feature_score(snapshot: dict) -> float:
    return 65.0 if snapshot.get("policy_bias") == "积极" else 50.0

