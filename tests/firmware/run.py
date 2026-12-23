"""Build the firmware test against fake ESP-IDF events on a development host."""

import subprocess
import tempfile
from pathlib import Path

here = Path(__file__).resolve().parent
source = here.parents[1] / "components" / "tuya_beacon_p1"
with tempfile.TemporaryDirectory() as directory:
    temp = Path(directory)
    for header in (
        "components/api/api_server.h",
        "components/api/user_services.h",
        "components/esp32_ble/ble.h",
        "core/component.h",
        "core/hal.h",
        "core/helpers.h",
    ):
        path = temp / "esphome" / header
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    test = temp / "transmitter"
    subprocess.run(
        [
            "c++",
            "-std=c++17",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-DUSE_API_NOISE_PSK_FROM_YAML",
            f"-I{source}",
            f"-I{temp}",
            str(here / "test.cpp"),
            "-o",
            str(test),
        ],
        check=True,
    )
    subprocess.run([str(test)], check=True)
    print("Firmware state machine passed")
