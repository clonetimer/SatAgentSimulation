"""Steady radiating face coupled to a node through an optional contact conductance."""
from dataclasses import dataclass
import math

SIGMA_W_M2_K4 = 5.670374419e-8
SURFACE_FIELDS = ("normal_b", "space_view_factor", "earth_view_factor", "contact_conductance_w_k")


@dataclass(frozen=True)
class RadiatorSurface:
    normal_b: tuple[float, float, float]
    space_visibility: float
    earth_visibility: float
    conductance_w_k: float | None


def radiator_surface_row(face_k, net_w, earth, space):
    return {
        "thermal.radiator.surface_temperature_k": face_k,
        "thermal.radiator.net_heat_rejection_w": net_w,
        "thermal.radiator.earth_view_factor": earth,
        "thermal.radiator.space_view_factor": space,
    }


def installed_surface(values, prefix="radiator_"):
    if not any(prefix + key in values for key in SURFACE_FIELDS):
        return None
    normal = values.get(prefix + "normal_b", (0., 0., -1.))
    if not (isinstance(normal, (tuple, list)) and len(normal) == 3
            and all(type(v) in (float, int) and math.isfinite(v) for v in normal)
            and math.isclose(math.hypot(*normal), 1., abs_tol=1e-6)):
        raise ValueError("散热面法线须为三维单位向量")
    space = values.get(prefix + "space_view_factor", 1.)
    earth = values.get(prefix + "earth_view_factor", 1.)
    conductance = values.get(prefix + "contact_conductance_w_k")
    for value in (space, earth):
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("散热面可见比例须在 0 和 1 之间")
    if conductance is not None and (type(conductance) not in (float, int)
                                     or not math.isfinite(conductance) or conductance < 0):
        raise ValueError("散热器接触热导须为有限非负数")
    length = math.hypot(*normal)
    return RadiatorSurface(tuple(value / length for value in normal), space, earth, conductance)


def surface_exchange(surface, node_k, area_m2, emissivity, sink_k, earth_view,
                     earth_ir_w_m2=234., absorbed_shortwave_w=0., maximum_rejection_w=math.inf):
    """Return face temperature, signed node cooling, and the two effective view factors."""
    earth = surface.earth_visibility * earth_view
    space = surface.space_visibility * (1. - earth_view)
    emission = area_m2 * emissivity * SIGMA_W_M2_K4 * (earth + space)
    absorbed = area_m2 * emissivity * (earth * earth_ir_w_m2 + space * SIGMA_W_M2_K4 * sink_k**4)
    absorbed += absorbed_shortwave_w
    conductance = surface.conductance_w_k
    if conductance is None:
        return node_k, min(maximum_rejection_w, emission * node_k**4 - absorbed), earth, space
    if not conductance:
        face_k = (absorbed / emission)**.25 if emission else node_k
        return face_k, 0., earth, space
    # Solve G(Tnode - Tface) = emission - absorption. The residual is monotonic
    # and the solution is bracketed by the node and free radiative temperatures.
    radiative_k = (absorbed / emission)**.25 if emission else node_k + absorbed / conductance
    low, high = sorted((node_k, radiative_k))
    for _ in range(36):
        face_k = (low + high) / 2.
        if min(maximum_rejection_w, emission * face_k**4 - absorbed) > conductance * (node_k - face_k):
            high = face_k
        else:
            low = face_k
    face_k = (low + high) / 2.
    return face_k, conductance * (node_k - face_k), earth, space
