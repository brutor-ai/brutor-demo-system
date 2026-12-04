"""The guardrail configurations setup creates name exactly the surfaces the
Control Plane has: its surfaces map is complete or refused (422
`guardrail_surfaces_incomplete`, which lists the missing and the unknown
names), so one surface too many is as fatal as one too few."""

import setup
from test_runtime_hooks import FakeCP

# The Control Plane's guardrail surfaces, in its order: the switches of
# `GuardrailSurfaceToggles` and `GUARDRAIL_CHECK_SURFACES`.
CONTROL_PLANE_SURFACES = (
    "chat_input", "chat_output",
    "embeddings_input",
    "image_gen_input", "image_gen_output",
    "audio_tts_input", "audio_tts_output",
    "audio_stt_input", "audio_stt_output",
    "video_gen_input", "video_gen_output",
    "batch_input", "batch_output",
    "moderation_input",
    "mcp_input", "mcp_output",
    "skill_input", "skill_output",
    "a2a_inbound", "a2a_outbound",
)


def test_setup_knows_the_control_planes_surfaces_and_no_other():
    assert setup.ALL_SURFACES == CONTROL_PLANE_SURFACES


def _created_configs():
    posts = []
    cp = FakeCP({("GET", "/v1/admin/guardrails/configs"): {"configs": []},
                 ("POST", "/v1/admin/guardrails/configs"):
                     lambda b: posts.append(b) or (201, {"config": {"id": f"gc-{len(posts)}"}})})
    prov = setup.Provisioner.__new__(setup.Provisioner)
    prov.cp = prov.raw = cp
    prov.ids = {"org_group_id": "rg-org"}
    prov.env = {}
    prov._guardrails(["rg-demo", "rg-fraud"])
    return posts


def test_every_config_sends_the_whole_map_of_known_surfaces():
    posts = _created_configs()
    assert [p["name"] for p in posts] == [setup.BASELINE_GUARDRAIL_NAME, setup.GUARDRAIL_NAME]
    for payload in posts:
        assert tuple(payload["surfaces"]) == CONTROL_PLANE_SURFACES
        assert all(isinstance(v, bool) for v in payload["surfaces"].values())


def test_each_check_names_only_known_surfaces():
    for payload in _created_configs():
        builtin = payload["builtin"]
        for key, value in builtin.items():
            if key.endswith("_surfaces"):
                assert set(value) <= set(CONTROL_PLANE_SURFACES), key
            if key.endswith("_per_surface"):
                assert set(value) <= set(CONTROL_PLANE_SURFACES), key


def test_the_baseline_and_the_system_config_switch_on_what_they_say():
    baseline, system = _created_configs()
    assert {s for s, on in baseline["surfaces"].items() if on} == {"chat_input", "mcp_input", "mcp_output",
                                                                    "a2a_inbound"}
    assert {s for s, on in system["surfaces"].items() if on} == {"chat_output"}
