"""Every executable satellite-browser object exposes its declared model parameters."""
import pytest

from sat_sim.capability_registry import get_capability
from sat_sim.form_schema import capability_form_schema
from sat_sim.workbench_catalog import workbench_presentation_catalog
from sat_sim.workbench_scene_catalog import build_scene_catalog


def catalog_capabilities():
    objects = build_scene_catalog(workbench_presentation_catalog())["objects"]
    return sorted({obj["execution_capability_id"] for obj in objects if obj.get("execution_capability_id")})


@pytest.mark.parametrize("capability_id", catalog_capabilities())
def test_all_declared_parameters_reachable_across_backends(capability_id):
    parameters = get_capability(capability_id).data["parameters"]
    backends = parameters.get("physics_backend", {}).get("enum", ())
    reachable = set()
    for backend in [None, *backends]:
        schema = capability_form_schema(capability_id, physics_backend=backend)
        reachable.update(
            field["path"].removeprefix("parameters.values.")
            for field in schema["fields"] if field["path"].startswith("parameters.values.")
        )
    assert reachable == set(parameters)
