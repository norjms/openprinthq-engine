"""Per-printer discovery of the light, chamber sensor, tools and levelling."""

from backend.app.services.klipper.controls import NONE_CHOICE, discover, light_is_on

# Trimmed from a real Snapmaker U1 (paxx12 firmware): the light is a white-only
# [led], and four output pins switch the tool heaters.
U1_OBJECTS = [
    "extruder",
    "extruder1",
    "extruder2",
    "extruder3",
    "heater_bed",
    "temperature_sensor cavity",
    "fan",
    "fan_generic cavity_fan",
    "led cavity_led",
    "output_pin e0_heat_sw",
    "output_pin e1_heat_sw",
    "output_pin e2_heat_sw",
    "output_pin e3_heat_sw",
    "bed_mesh",
    "resonance_tester",
    "gcode_macro AUTO_BED_MESH_CALIBRATE",
    "gcode_macro T4",
]
U1_SETTINGS = {
    "led cavity_led": {"white_pin": "PA10", "initial_white": 0.0},
    "output_pin e0_heat_sw": {"pin": "!e0:PB7", "value": 1.0},
    "stepper_z": {"endstop_pin": "tmc2209_stepper_z:virtual_endstop", "position_endstop": 0.0},
}


def test_u1_light_is_its_white_led_and_never_a_heater_switch():
    c = discover(U1_OBJECTS, U1_SETTINGS)
    assert c.light is not None
    assert c.light_source == "auto"
    assert c.light.on_gcode == "SET_LED LED=cavity_led WHITE=1"
    assert c.light.off_gcode == "SET_LED LED=cavity_led WHITE=0"
    assert [x.key for x in c.light_candidates] == ["led cavity_led"]


def test_u1_tools_chamber_and_levelling():
    c = discover(U1_OBJECTS, U1_SETTINGS)
    assert c.extruders == ["extruder", "extruder1", "extruder2", "extruder3"]
    assert c.chamber_object == "temperature_sensor cavity"
    assert c.level_command is None  # no quad_gantry_level / z_tilt on a U1
    assert c.bed_mesh is True
    assert c.input_shaper is True
    assert c.z_offset_apply == "Z_OFFSET_APPLY_ENDSTOP"


def test_voron_caselight_pin_with_its_own_scale():
    c = discover(
        ["output_pin caselight", "neopixel sb_leds", "quad_gantry_level", "extruder"],
        {
            "output_pin caselight": {"pwm": True, "scale": 100.0},
            "stepper_z": {"endstop_pin": "probe:z_virtual_endstop"},
        },
    )
    assert c.light is not None
    assert c.light.on_gcode == "SET_PIN PIN=caselight VALUE=100"
    assert c.light.off_gcode == "SET_PIN PIN=caselight VALUE=0"
    assert c.level_command == "QUAD_GANTRY_LEVEL"
    assert c.z_offset_apply == "Z_OFFSET_APPLY_PROBE"


def test_neopixel_channels_follow_its_colour_order():
    c = discover(["neopixel chamber_lights"], {"neopixel chamber_lights": {"color_order": ["GRBW"]}})
    assert c.light.on_gcode == "SET_LED LED=chamber_lights RED=1 GREEN=1 BLUE=1 WHITE=1"


def test_two_lights_are_not_guessed_and_the_pick_is_used():
    objects = ["led top_light", "neopixel bed_light", "extruder"]
    c = discover(objects, {})
    assert c.light is None
    assert c.as_status()["light_needs_choice"] is True
    picked = discover(objects, {}, {"light": "neopixel bed_light"})
    assert picked.light.key == "neopixel bed_light"
    assert picked.light_source == "chosen"
    off = discover(objects, {}, {"light": NONE_CHOICE})
    assert off.light is None
    assert off.as_status()["light_needs_choice"] is False


def test_a_pick_the_printer_no_longer_has_falls_back_to_discovery():
    c = discover(["led cavity_led"], {"led cavity_led": {"white_pin": "PA10"}}, {"light": "output_pin caselight"})
    assert c.light.key == "led cavity_led"
    assert c.light_source == "auto"


def test_macro_pair_is_a_candidate_but_the_single_light_object_wins():
    objects = ["output_pin caselight", "gcode_macro LIGHTS_ON", "gcode_macro LIGHTS_OFF"]
    c = discover(objects, {})
    assert [x.key for x in c.light_candidates] == ["output_pin caselight", "macro LIGHTS_ON/LIGHTS_OFF"]
    assert c.light.key == "output_pin caselight"


def test_macro_only_printer_uses_its_macro_pair():
    c = discover(["gcode_macro CASELIGHT_ON", "gcode_macro CASELIGHT_OFF", "extruder"], {})
    assert c.light.on_gcode == "CASELIGHT_ON"
    assert c.light.off_gcode == "CASELIGHT_OFF"


def test_unnamed_output_pins_are_never_lights():
    c = discover(["output_pin beeper", "output_pin pin_a", "output_pin heater_sw"], {})
    assert c.light is None
    assert c.light_candidates == []


def test_two_chamber_sensors_need_a_pick():
    objects = ["temperature_sensor chamber_top", "temperature_sensor chamber_bottom"]
    c = discover(objects, {})
    assert c.chamber_object is None
    assert c.as_status()["chamber_needs_choice"] is True
    assert discover(objects, {}, {"chamber": "temperature_sensor chamber_top"}).chamber_object == (
        "temperature_sensor chamber_top"
    )


def test_light_state_readback():
    assert light_is_on({"color_data": [[0.0, 0.0, 0.0, 1.0]]}) is True
    assert light_is_on({"color_data": [[0.0, 0.0, 0.0, 0.0]]}) is False
    assert light_is_on({"value": 0.5}) is True
    assert light_is_on({"value": 0}) is False
    assert light_is_on(None) is None


def test_the_macro_that_resumes_after_a_power_cut_is_found_by_its_name():
    def found(*names):
        return discover([f"gcode_macro {n}" for n in names], {}).as_status()["power_loss_resume"]

    assert found("RESUME", "PAUSE", "RESUME_INTERRUPTED", "clear_last_file") == "RESUME_INTERRUPTED"
    assert found("Resume_after_power_loss") == "Resume_after_power_loss"
    assert found("PLR_RESUME", "PLR_RESUME_CLEAR", "PLR_SAVE") == "PLR_RESUME"
    # No such macro, a hidden one, one that only prepares it, and two that could both be meant.
    for names in (
        ("RESUME", "POWER_OFF_PRINTER"),
        ("_RESUME_INTERRUPTED",),
        ("SAVE_POWER_LOSS_RESUME",),
        ("RESUME_INTERRUPTED", "POWER_LOSS_RESUME"),
    ):
        assert found(*names) is None
    assert discover(["output_pin resume_power_loss"], {}).power_loss_resume is None
