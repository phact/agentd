"""
Android tools (agentd.devices.android) against a fake adb that logs what it
was asked and answers with canned output; and, with AGENTD_LIVE=1 and a
device attached, read-only calls on the real device (screenshot, UI, apps).
A narrow session (android_scope) against the same fake adb; and, with
AGENTD_LIVE=1 and AGENTD_LIVE_PHONE=<serial> (an emulator), in its Settings app.
"""
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from agentd.devices import android as an
from agentd.egress.approvals import Approvals

UI_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation="0">
<node text="" class="android.widget.FrameLayout" clickable="false" bounds="[0,0][1080,1920]">
  <node text="Inbox" content-desc="" resource-id="com.x:id/title" class="android.widget.TextView" clickable="false" bounds="[40,100][400,180]"/>
  <node text="" content-desc="Compose" resource-id="com.x:id/fab" class="android.widget.ImageButton" clickable="true" bounds="[880,1700][1040,1860]"/>
  <node text="Send message" content-desc="" class="android.widget.Button" clickable="true" bounds="[100,1500][500,1600]"/>
  <node text="" content-desc="" class="android.view.View" clickable="false" bounds="[0,0][10,10]"/>
</node></hierarchy>"""
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (1080).to_bytes(4, "big") + (1920).to_bytes(4, "big") + b"rest"


@pytest.fixture
def fake_adb(tmp_path):
    log = tmp_path / "adb.log"
    script = tmp_path / "adb"
    script.write_text(f"""#!{sys.executable}
import sys, json, os
args = sys.argv[1:]
open({str(log)!r}, "a").write(json.dumps(args) + "\\n")
if args[:2] == ["-s", "SER"]:
    args = args[2:]
if args[:2] == ["exec-out", "screencap"]:
    sys.stdout.buffer.write({PNG!r})
elif args[:2] == ["exec-out", "uiautomator"] and os.path.exists({str(tmp_path / "moving")!r}):
    print("ERROR: could not get idle state.")  # what it says of a screen that keeps moving
elif args[:1] == ["push"]:
    open({str(tmp_path / "pushed")!r}, "w").write(args[2])
elif args[:1] == ["exec-out"] and "UiDump" in args[1]:
    if not os.path.exists({str(tmp_path / "pushed")!r}):
        print("Aborted")
    else:
        assert open({str(tmp_path / "pushed")!r}).read() in args[1]
        sys.stdout.write({UI_XML!r})
elif args[:2] == ["exec-out", "uiautomator"]:
    sys.stdout.write(open({str(tmp_path / "ui.xml")!r}).read() if os.path.exists({str(tmp_path / "ui.xml")!r}) else {UI_XML!r})
elif args[:3] == ["shell", "dumpsys", "window"]:
    print("  mCurrentFocus=Window{{bebf7db u0 " + open({str(tmp_path / "front")!r}).read().strip() + "}}")
elif args[:4] == ["shell", "pm", "list", "packages"]:
    print("package:com.google.android.gm\\npackage:com.whatsapp\\npackage:com.blemic.bridge")
elif args[:1] == ["devices"]:
    print("List of devices attached\\nSER device product:x model:Pixel_8 device:y transport_id:1")
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    def calls():
        return [json.loads(l)[2:] for l in log.read_text().splitlines()] if log.exists() else []
    return str(script), calls


def test_parse_ui_and_escape():
    els = an.parse_ui(UI_XML)
    assert [(e["text"], e["desc"]) for e in els] == [("Inbox", None), (None, "Compose"), ("Send message", None)]
    assert els[1]["center"] == [960, 1780] and els[1]["clickable"] and els[1]["id"] == "com.x:id/fab"
    assert an.escape_text("hi there (you) $5") == r"hi%sthere%s\(you\)%s\$5"


def test_actions_with_permission(fake_adb, tmp_path):
    adb, calls = fake_adb
    phone = an.Android(serial="SER", workspace=tmp_path, apps={"com.google.android.gm"}, allowed=True, adb=adb)
    shot = phone.screenshot()
    assert Path(shot["path"]).read_bytes() == PNG and (shot["width"], shot["height"]) == (1080, 1920)
    assert Path(shot["path"]).parent == tmp_path / ".agentd" / "phone"
    assert phone.tap_text("compose")["tapped"]["center"] == [960, 1780]
    assert phone.tap_text("send")["tapped"]["text"] == "Send message"
    with pytest.raises(LookupError):
        phone.tap_text("nonexistent")
    phone.type("hi there")
    phone.key("back")
    phone.swipe(1, 2, 3, 4)
    phone.open("com.google.android.gm")
    with pytest.raises(an.PhoneAccessError, match="allowed apps"):
        phone.open("com.whatsapp")
    with pytest.raises(ValueError):
        phone.open("com.x; rm -rf /")
    assert phone.list_apps() == ["com.google.android.gm"]
    made = calls()
    assert ["shell", "input", "tap", "960", "1780"] in made
    assert ["shell", "input", "text", "hi%sthere"] in made
    assert ["shell", "input", "keyevent", "4"] in made
    assert ["shell", "monkey", "-p", "com.google.android.gm", "--pct-syskeys", "0", "-c",
            "android.intent.category.LAUNCHER", "1"] in made
    assert phone.devices()[0] == {"serial": "SER", "state": "device", "model": "Pixel_8"}


def test_a_screen_that_keeps_moving_is_read_too(fake_adb, tmp_path, monkeypatch):
    """`uiautomator dump` gives up on a screen that won't hold still: agentd's reader is
    put on the phone and used, and used first for a while after."""
    adb, calls = fake_adb
    monkeypatch.setattr(an, "_RESTLESS", {})
    (tmp_path / "moving").write_text("")
    phone = an.Android(serial="SER", workspace=tmp_path, allowed=True, adb=adb)
    assert [e["text"] for e in phone.ui() if e["text"]] == ["Inbox", "Send message"]
    kinds = [c[0] + (" uiautomator" if c[1] == "uiautomator" else "") for c in calls()]
    assert kinds == ["exec-out uiautomator", "exec-out", "push", "exec-out"]
    assert phone.tap_text("compose")["tapped"]["center"] == [960, 1780]
    assert len([c for c in calls() if c[:2] == ["exec-out", "uiautomator"]]) == 1, "not the slow one again"
    assert len([c for c in calls() if c[0] == "push"]) == 1

    # a screen neither can read says so, in words
    monkeypatch.setattr(an, "_RESTLESS", {})
    (tmp_path / "moving").unlink()
    (tmp_path / "ui.xml").write_text("")
    with pytest.raises(RuntimeError, match="couldn't read the phone's screen"):
        phone.ui()


def test_lease_via_approvals(fake_adb, tmp_path):
    adb, calls = fake_adb
    approvals = Approvals(allow_file=tmp_path / "allow.toml")
    phone = an.Android(serial="SER", workspace=tmp_path, approvals=approvals, adb=adb)
    with pytest.raises(an.PhoneAccessError, match="request_phone"):
        phone.tap(1, 1)
    req = phone.request(10, "check the 2FA code")
    assert req["status"] == "pending" and approvals.items[req["id"]].details == {"device": "SER", "minutes": 10}
    with pytest.raises(an.PhoneAccessError):
        phone.tap(1, 1)
    approvals.decide(req["id"], "once")
    phone.tap(1, 1)
    assert 590 < phone.lease_until - time.time() <= 600
    phone.lease_until = time.time() - 1  # the lease ran out
    with pytest.raises(an.PhoneAccessError):
        phone.ui()
    assert not any(c[:3] == ["shell", "input", "tap"] and c != ["shell", "input", "tap", "1", "1"] for c in calls())


def test_skills_registration(fake_adb, tmp_path):
    from agentd.tool_decorator import FUNCTION_REGISTRY, SCHEMA_REGISTRY

    adb, _ = fake_adb
    an.enable_android_skills(an.Android(serial="SER", workspace=tmp_path, allowed=True, adb=adb))
    try:
        assert {"phone_screenshot", "phone_tap_text", "request_phone"} <= set(FUNCTION_REGISTRY)
        assert SCHEMA_REGISTRY["phone_tap"]["function"]["parameters"]["properties"]["x"]["type"] == "integer"
        assert FUNCTION_REGISTRY["phone_ui"]()[0]["text"] == "Inbox"
        assert "expires" not in SCHEMA_REGISTRY["request_phone"]["function"]["description"]  # no approver
        an.enable_android_skills(an.Android(serial="SER", workspace=tmp_path, adb=adb,
                                            approvals=Approvals(allow_file=tmp_path / "a.toml", expire=900)))
        assert "within 15 minutes expires" in SCHEMA_REGISTRY["request_phone"]["function"]["description"]
    finally:
        for f in an.TOOLS:
            FUNCTION_REGISTRY.pop(f.__name__, None)
            SCHEMA_REGISTRY.pop(f.__name__, None)


@pytest.mark.skipif(not os.environ.get("AGENTD_LIVE") or an.find_adb() is None, reason="set AGENTD_LIVE=1, needs adb")
def test_live_read_only(tmp_path):
    probe = an.Android(allowed=True, workspace=tmp_path)
    devices = [d for d in probe.devices() if d["state"] == "device"]
    if not devices:
        pytest.skip("no device attached")
    phone = an.Android(serial=devices[0]["serial"], allowed=True, workspace=tmp_path)
    shot = phone.screenshot()
    assert Path(shot["path"]).stat().st_size > 1000 and shot["width"] and shot["height"]
    assert phone.ui(), "the screen has elements"
    assert isinstance(phone.list_apps(), list)


SHOP = "com.shop.app"
SHOP_XML = f"""<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation="0">
<node text="" package="{SHOP}" class="android.widget.FrameLayout" clickable="false" bounds="[0,0][1080,1920]">
  <node text="Cart" package="{SHOP}" class="android.widget.TextView" clickable="false" bounds="[40,100][400,180]"/>
  <node text="" package="{SHOP}" class="android.view.ViewGroup" clickable="true" bounds="[100,300][900,400]">
    <node text="Add to cart" package="{SHOP}" class="android.widget.TextView" clickable="false" bounds="[120,310][600,390]"/>
  </node>
  <node text="" content-desc="Checkout" package="{SHOP}" class="android.view.ViewGroup" clickable="true" bounds="[100,1500][900,1700]">
    <node text="Place your order" package="{SHOP}" class="android.widget.TextView" clickable="false" bounds="[120,1510][600,1590]"/>
    <node text="$41.20" package="{SHOP}" class="android.widget.TextView" clickable="false" bounds="[620,1510][880,1590]"/>
  </node>
</node>
<node text="" package="com.android.systemui" class="android.widget.FrameLayout" clickable="false" bounds="[0,1800][1080,1920]">
  <node text="" content-desc="Home" package="com.android.systemui" class="android.widget.ImageView" clickable="true" bounds="[440,1800][640,1920]"/>
</node></hierarchy>"""


def test_under_a_finger():
    assert an.under(SHOP_XML, 700, 1550) == (SHOP, ["Checkout", "Place your order", "$41.20"]), "the button, whole"
    assert an.under(SHOP_XML, 130, 320) == (SHOP, ["Add to cart"])
    assert an.under(SHOP_XML, 50, 120) == (SHOP, ["Cart"]), "nothing clickable there: the text itself"
    assert an.under(SHOP_XML, 500, 1850) == ("com.android.systemui", ["Home"]), "drawn over the app"
    assert an.under(SHOP_XML, 2000, 50) == ("", [])
    row = SHOP_XML.replace('<node text="Cart" ', '<node text="Bananas" ').replace(
        'clickable="false" bounds="[0,0][1080,1920]"', 'clickable="true" bounds="[0,0][1080,1920]"')
    assert an.under(row, 50, 900) == (SHOP, ["Bananas"]), "a row says its own, not the buttons in it"
    assert an.under(row, 130, 320) == (SHOP, ["Add to cart"])


def test_a_phone_scope_names_its_apps():
    from agentd.devices.android_scope import KEYS, Scope

    scope = Scope.from_dict({"apps": [SHOP], "actions": 9, "minutes": 1.5})
    assert scope.keys == KEYS and "home" not in KEYS and Scope.from_dict(scope.to_dict()) == scope
    assert scope.describe() == [f"the phone: open and use {SHOP}",
                                "at most 9 actions, 1.5 min"]
    for bad in ({}, {"apps": ["Amazon"]}, {"apps": [SHOP], "keys": ["hom"]}, {"apps": [SHOP], "actions": 0},
                {"apps": [SHOP], "minutes": -1}, {"apps": [SHOP], "taps": 3}):
        with pytest.raises(ValueError):
            Scope.from_dict(bad)


def test_scoped_session_has_only_its_scope(fake_adb, tmp_path):
    from agentd.devices.android_scope import Scope
    from agentd.tool_decorator import ToolSet

    adb, calls = fake_adb
    (tmp_path / "ui.xml").write_text(SHOP_XML)
    front = tmp_path / "front"
    front.write_text("com.android.launcher3/.Launcher")
    main = an.Android(serial="SER", workspace=tmp_path, adb=adb, approvals=Approvals(allow_file=tmp_path / "a.toml"))
    s = main.scoped(Scope.from_dict({"apps": [SHOP], "actions": 6, "minutes": 2}),
                    workspace=tmp_path / "run")
    tools = ToolSet()
    an.enable_android_skills(s, tools=tools)
    assert "request_phone" not in tools.functions and "phone_tap" in tools.functions, "nobody to ask for more"
    assert s.list_apps() == [], "of what's installed, only its own"

    # Something else has the screen: nothing is read or touched; its own app is how it gets in.
    for refused in (s.ui, s.screenshot, lambda: s.tap(130, 320), lambda: s.type("hi"), lambda: s.key("back")):
        with pytest.raises(an.PhoneAccessError, match="com.android.launcher3 has the screen"):
            refused()
    with pytest.raises(an.PhoneAccessError, match="allowed apps"):
        s.open("com.whatsapp")
    assert not [c for c in calls() if c[:2] == ["shell", "input"] or c[1:2] == ["monkey"]]
    s.open(SHOP)
    front.write_text(f"{SHOP}/.MainActivity")

    assert s.tap_text("add to cart")["tapped"]["text"] == "Add to cart"
    assert len([c for c in calls() if c[:2] == ["exec-out", "uiautomator"]]) == 1, "one look for the tap"
    with pytest.raises(LookupError, match="nothing on screen says 'buy again'"):
        s.tap_text("buy again")  # the app changed: the script stops there
    with pytest.raises(an.PhoneAccessError, match="is on com.android.systemui"):
        s.swipe(500, 1850, 500, 900)
    with pytest.raises(an.PhoneAccessError, match="is on com.android.systemui"):
        s.tap(500, 1850)  # the navigation bar, over the app
    with pytest.raises(an.PhoneAccessError, match="may not press home"):
        s.key("home")
    s.type("bananas")
    s.key("enter")
    s.swipe(500, 1200, 500, 600)
    made = calls()
    assert ["shell", "input", "tap", "360", "350"] in made and ["shell", "input", "text", "bananas"] in made
    assert not [c for c in made if c[:3] == ["shell", "input", "tap"] and c[3:] != ["360", "350"]]
    assert not [c for c in made if c[:3] == ["shell", "input", "swipe"] and c[3:5] != ["500", "1200"]]
    assert ["shell", "input", "keyevent", "3"] not in made

    # Six actions (open, tap, type, enter, swipe, and one more); then none.
    s.key("back")
    with pytest.raises(an.PhoneAccessError, match="made its 6 actions"):
        s.key("back")
    with pytest.raises(an.PhoneAccessError, match="made its 6 actions"):
        s.ui()
    s.close()
    assert calls()[-1] == ["shell", "input", "keyevent", "3"], "left on the home screen"
    report = s.scope_report()
    assert report["actions"] == 6 and report["ended"] == "this session made its 6 actions"
    assert {"what": "tap", "on": "Add to cart", "app": SHOP, "times": 1} in report["did"]
    assert {"what": "type", "app": SHOP, "times": 1} in report["did"] and "bananas" not in str(report)
    assert {"what": "tap", "on": "Home", "app": "com.android.systemui", "times": 1} in report["blocked"]
    assert {"what": "swipe", "on": "Home", "app": "com.android.systemui", "times": 1} in report["blocked"]
    assert {"what": "key", "on": "home", "times": 1} in report["blocked"]
    assert {"what": "open", "on": "com.whatsapp", "times": 1} in report["blocked"]
    assert main.scope is None and main.lease_until == 0, "the phone it came from is as it was"


def test_scoped_minutes_run_out(fake_adb, tmp_path):
    from agentd.devices.android_scope import Scope

    adb, calls = fake_adb
    (tmp_path / "ui.xml").write_text(SHOP_XML)
    (tmp_path / "front").write_text(f"{SHOP}/.MainActivity")
    s = an.Android(serial="SER", adb=adb).scoped(Scope.from_dict({"apps": [SHOP], "minutes": 1}), workspace=tmp_path)
    assert s.ui()[0]["text"] == "Cart"
    s._scope_until = time.time() - 1
    with pytest.raises(an.PhoneAccessError, match="1 minutes are up"):
        s.ui()
    s.close()
    assert not [c for c in calls() if c[:2] == ["shell", "input"]], "it did nothing: the phone is left as it is"


@pytest.mark.skipif(not os.environ.get("AGENTD_LIVE") or not os.environ.get("AGENTD_LIVE_PHONE") or an.find_adb() is None,
                    reason="set AGENTD_LIVE=1 and AGENTD_LIVE_PHONE=<an emulator's serial>")
def test_live_scoped_session_in_settings(tmp_path):
    from agentd.devices.android_scope import Scope

    settings = "com.android.settings"
    phone = an.Android(serial=os.environ["AGENTD_LIVE_PHONE"])
    phone._run("shell", "am", "force-stop", settings)  # from its first screen
    s = phone.scoped(
        Scope.from_dict({"apps": [settings], "actions": 12, "minutes": 2}), workspace=tmp_path)
    try:
        s.key("wakeup")
        s.open(settings)
        for _ in range(20):
            if s._front() == settings:
                break
            time.sleep(0.5)
        elements = s.ui()
        assert any("network" in (e["text"] or "").lower() for e in elements), [e["text"] for e in elements][:20]
        with pytest.raises(LookupError):
            s.tap_text("place your order")
        assert "network" in s.tap_text("network")["tapped"]["text"].lower()
        time.sleep(1.5)
        assert s._front() == settings and not any((e["text"] or "").lower() == "battery" for e in s.ui()), "went in"
        s.key("back")
        time.sleep(1)
        s.swipe(500, 1400, 500, 700)
        assert s._front() == settings
        with pytest.raises(an.PhoneAccessError, match="may not press home"):
            s.key("home")
    finally:
        s.close()
    time.sleep(1.5)
    with pytest.raises(an.PhoneAccessError):
        s.ui()  # over; and the launcher has the screen
    report = s.scope_report()
    assert {"what": "open", "on": settings, "times": 1} in report["did"]
    assert [d for d in report["did"] if d["what"] == "tap" and "network" in d["on"].lower()], report
    assert report["blocked"] == [{"what": "key", "on": "home", "times": 1}]


def test_two_phones_in_their_own_tool_sets(fake_adb, tmp_path):
    from agentd.tool_decorator import FUNCTION_REGISTRY, ToolSet

    adb, _ = fake_adb
    before = an._PHONE, FUNCTION_REGISTRY.get("phone_ui")
    mine, theirs = ToolSet(), ToolSet()
    an.enable_android_skills(an.Android(serial="SER", workspace=tmp_path, allowed=True, adb=adb), tools=mine)
    an.enable_android_skills(an.Android(serial="SER", workspace=tmp_path, adb=adb,
                                        approvals=Approvals(allow_file=tmp_path / "a.toml", expire=900)), tools=theirs)
    assert mine.functions["phone_ui"]()[0]["text"] == "Inbox"
    with pytest.raises(an.PhoneAccessError, match="request_phone"):
        theirs.functions["phone_ui"](), "the other phone has no lease"
    assert "expires" not in mine.schemas["request_phone"]["function"]["description"]
    assert "within 15 minutes expires" in theirs.schemas["request_phone"]["function"]["description"]
    assert mine.schemas["phone_tap"]["function"]["parameters"]["properties"]["x"]["type"] == "integer"
    assert (an._PHONE, FUNCTION_REGISTRY.get("phone_ui")) == before, "nothing global"
