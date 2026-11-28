import pytest
import imaging.woodblock as mod

CASES = [
    ("wbp_register_rescale", (1,)),
    ("wbp_ink_depth", (1,)),
    ("wbp_plate_wear", (1,)),
    ("wbp_dry_cycle", (1,)),
    ("wbp_proof_white", (1,)),
    ("wbp_batch_seed", (1,)),
    ("load_woodblock", (1,)),
    ("build_woodblock", (1,)),
    ("render_woodblock", (1,)),
    ("validate_woodblock", (1,)),
    ("metrics_woodblock", (1,)),
    ("audit_woodblock", (1,)),
    ("fallback_woodblock", (1,)),
    ("determinism_woodblock", (1,)),
    ("replay_woodblock", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
