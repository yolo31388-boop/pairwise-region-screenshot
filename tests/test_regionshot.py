import pytest
import desktop.regionshot as mod

CASES = [
    ("rgs_screen_origin", (1,)),
    ("rgs_target_monitor", (1,)),
    ("rgs_stable_frame", (1,)),
    ("rgs_crop_selection", (1,)),
    ("rgs_overlay_destroy", (1,)),
    ("rgs_session_isolate", (1,)),
    ("load_regionshot", (1,)),
    ("build_regionshot", (1,)),
    ("render_regionshot", (1,)),
    ("validate_regionshot", (1,)),
    ("metrics_regionshot", (1,)),
    ("audit_regionshot", (1,)),
    ("fallback_regionshot", (1,)),
    ("determinism_regionshot", (1,)),
    ("replay_regionshot", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
