import configparser
import plistlib
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


def test_launchd_plist_restarts_and_pins_the_time_zone():
    plist = plistlib.loads((DEPLOY / "com.example.sgbus.plist").read_bytes())
    assert plist["KeepAlive"] is True
    assert plist["EnvironmentVariables"]["TZ"] == "Asia/Singapore"
    assert plist["ProgramArguments"][-1].endswith("/bus_feeder.py")


def test_systemd_unit_restarts_and_pins_the_time_zone():
    unit = configparser.ConfigParser(interpolation=None)
    unit.optionxform = str
    unit.read(DEPLOY / "sgbus.service")
    assert unit["Service"]["Restart"] == "on-failure"
    assert unit["Service"]["Environment"] == "TZ=Asia/Singapore"
    assert unit["Service"]["ExecStart"].endswith("bus_feeder.py")
