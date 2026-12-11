"""Read-only versions for registered research definitions, not data snapshots."""
from hashlib import sha256

from app.factors.registry import factor_calculation_order, get_factor
from app.services.mining_schedule import mining_factor_snapshot
from app.services.research_plan import _canonical


def registered_factor_version(factor_ids: list[str]) -> str:
    """Observe formula definitions and dependency identity, without evaluating factors."""
    if not factor_ids or any(get_factor(fid) is None for fid in factor_ids):
        raise ValueError("研究因子必须是已登记的定义")
    order = factor_calculation_order(factor_ids)
    definitions = mining_factor_snapshot(factor_ids)
    for item in definitions:
        spec = get_factor(item["id"])
        if spec is None:
            raise ValueError("因子定义已改变")
        item["input_windows"] = sorted(spec.input_windows)
        item["data_contract"] = spec.data_contract_json
        item["pit_source"] = spec.pit_source
        item["pit"] = spec.pit
        item["asset_types"] = sorted(spec.asset_types)
        item["null_policy"] = spec.null_policy
    return sha256(_canonical({"roots": sorted(set(factor_ids)), "order": order,
                              "definitions": definitions})).hexdigest()
