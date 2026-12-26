"""The rig's users: config, adding one, suggestions, choosing one (CLI, API)."""

import json
import logging
import threading
import time
import tomllib
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from helpers import wait_until
from typer.testing import CliRunner

from octacam import users
from octacam.cameras import CameraSystem
from octacam.cli import app
from octacam.config import (
    PluginConfig,
    RecordingSettings,
    apply_overrides,
    find_config_file,
    parse_config,
)
from octacam.controller import RecordingController
from octacam.web.app import create_app

runner = CliRunner()

RIG = """# The 2P rig (comments must survive adding a user)
[record]
fps = 100

[transfer]
directory = "{nas}/default"

[users.MD]
name = "Matthias Durrieu"
transfer_directory = "{nas}/MD/BallPushing_Imaging"

[users.MD.twophoton]
source = "{share}/MD"
"""


@pytest.fixture
def rig(tmp_path):
    nas, share = tmp_path / "nas", tmp_path / "share"
    for path in (
        nas / "MD" / "BallPushing_Imaging",
        nas / "MA",
        nas / "GE",
        share / "MD",
        share / "MA",
    ):
        path.mkdir(parents=True)
    (nas / "notes").mkdir()  # not initials
    config_dir = tmp_path / "rig"
    config_dir.mkdir()
    find_config_file(config_dir).write_text(RIG.format(nas=nas, share=share))
    return config_dir, nas, share


def test_users_are_read_from_the_rig_config(rig, caplog):
    config_dir, nas, share = rig
    path = find_config_file(config_dir)
    path.write_text(path.read_text() + '\n[users.bad]\nname = "x"\n')
    caplog.set_level(logging.WARNING, logger="octacam")
    config = parse_config(path)
    assert list(config.users) == ["MD"]
    md = config.users["MD"]
    assert md.name == "Matthias Durrieu"
    assert md.transfer_directory == f"{nas}/MD/BallPushing_Imaging"
    assert md.plugins == {"twophoton": {"source": f"{share}/MD"}}
    assert any('Ignoring user "bad"' in m for m in caplog.messages)


def test_adding_a_user_appends_and_keeps_the_rest(rig):
    config_dir, nas, share = rig
    before = find_config_file(config_dir).read_text()
    config = users.add_user(
        config_dir,
        "MA",
        name="Someone Else",
        transfer_directory=f"{nas}/MA",
        plugins={"twophoton": {"source": f"{share}/MA"}},
    )
    after = find_config_file(config_dir).read_text()
    assert after.startswith(before)  # comments and order untouched
    assert config.users["MA"].plugins == {"twophoton": {"source": f"{share}/MA"}}
    with pytest.raises(ValueError, match="already exists"):
        users.add_user(config_dir, "MA")
    with pytest.raises(ValueError, match="capital letters"):
        users.add_user(config_dir, "ma")
    tomllib.loads(find_config_file(config_dir).read_text())


def test_a_new_user_s_folders_are_suggested_from_the_others(rig):
    config_dir, nas, share = rig
    config = parse_config(find_config_file(config_dir))
    assert users.suggest_paths(config.users, "MA") == {
        "transfer_directory": str(nas / "MA"),
        "plugins": {"twophoton": {"source": str(share / "MA")}},
    }
    # The NAS's other initials folders are people who could be added.
    assert users.discover_initials(config.users) == ["GE", "MA"]
    assert users.path_status(str(nas / "MA")) == "ok"
    assert users.path_status(str(nas / "ZZ")) == "missing"
    assert users.path_status("~") == "ok"  # expanded, as the transfer does


def test_choosing_a_user_sets_their_destination(rig):
    config_dir, nas, _share = rig
    config = parse_config(find_config_file(config_dir))
    assert users.settings_for_user(config, "MD") == {
        "user": "MD",
        "transfer_directory": f"{nas}/MD/BallPushing_Imaging",
    }
    assert users.settings_for_user(config, "")["transfer_directory"] == f"{nas}/default"
    with pytest.raises(ValueError, match="unknown user 'XY'"):
        users.settings_for_user(config, "XY")
    # An explicit --set transfer.directory wins over the user's (Tommy's review:
    # a test take to /tmp went to the user's NAS folder).
    pinned = users.settings_for_user(config, "MD", pinned={"transfer.directory"})
    assert pinned == {"user": "MD"}


@pytest.fixture
def client(rig, tmp_path):
    config_dir, _nas, _share = rig
    config = parse_config(find_config_file(config_dir))
    settings = RecordingSettings.from_config(config)
    settings = settings.updated(relative_directory="261016_Exp/Fly1/001")
    controller = RecordingController(
        CameraSystem.pending(), settings, config_dir=config_dir
    )
    application = create_app(controller, config)
    with TestClient(application) as test_client:
        test_client.controller = controller
        yield test_client
    controller.close()


def test_the_gui_lists_picks_and_adds_users(client, rig):
    config_dir, nas, share = rig
    listing = client.get("/api/users").json()
    assert [u["initials"] for u in listing["users"]] == ["MD"]
    assert listing["active"] == ""
    assert listing["discovered"] == ["GE", "MA"]

    picked = client.post("/api/users/select", json={"initials": "MD"}).json()
    assert picked["active"] == "MD"
    assert picked["settings"]["transfer_directory"] == f"{nas}/MD/BallPushing_Imaging"
    assert client.post("/api/users/select", json={"initials": "XY"}).status_code == 422
    # The user is never set through the generic settings route.
    assert client.put("/api/settings", json={"user": "MA"}).status_code == 422

    guess = client.get("/api/users/suggest", params={"initials": "ma"}).json()
    assert guess["transfer_directory"] == str(nas / "MA")
    assert guess["transfer_status"] == "ok"
    added = client.post(
        "/api/users",
        json={
            "initials": "ma",
            "name": "Someone Else",
            "transfer_directory": guess["transfer_directory"],
            "plugins": {"twophoton": {"source": str(share / "MA")}},
        },
    ).json()
    assert added["active"] == "MA"
    assert [u["initials"] for u in added["users"]] == ["MA", "MD"]
    assert "[users.MA]" in find_config_file(config_dir).read_text()


def test_adding_a_user_keeps_the_sessions_set_overrides(rig):
    from octacam.config import apply_overrides

    config_dir, nas, _share = rig
    config = apply_overrides(
        parse_config(find_config_file(config_dir)), ["record.fps=42"]
    )
    controller = RecordingController(
        CameraSystem.pending(),
        RecordingSettings.from_config(config),
        config_dir=config_dir,
    )
    with TestClient(create_app(controller, config)) as client:
        added = client.post(
            "/api/users", json={"initials": "MA", "transfer_directory": str(nas / "MA")}
        )
        assert added.status_code == 200, added.text
        live = client.app.state.app_state.config
        assert live.record.fps == 42  # `--set record.fps=42`, not the file's 100
        assert sorted(live.users) == ["MA", "MD"]
        assert live.users["MA"].transfer_directory == str(nas / "MA")
    controller.close()


def test_the_user_list_does_not_rescan_the_nas_every_call(client, monkeypatch):
    # A hung CIFS mount would stall every listing.
    scans = []
    real = users.discover_initials
    monkeypatch.setattr(
        users, "discover_initials", lambda known: scans.append(1) or real(known)
    )
    assert client.get("/api/users").json()["discovered"] == ["GE", "MA"]
    assert client.get("/api/users").json()["discovered"] == ["GE", "MA"]
    assert len(scans) == 1
    client.post("/api/users", json={"initials": "MA"})  # MA is set up now
    assert client.get("/api/users").json()["discovered"] == ["GE"]
    assert len(scans) == 2


def test_each_user_gets_their_folder_name_back(client, rig):
    client.post("/api/users/select", json={"initials": "MD"})
    client.put("/api/settings", json={"relative_directory": "261016_MD/Fly3/002"})
    users.add_user(rig[0], "GE", transfer_directory=str(rig[1] / "GE"))
    client.app.state.app_state.config = parse_config(find_config_file(rig[0]))
    client.post("/api/users/select", json={"initials": "GE"})
    client.put("/api/settings", json={"relative_directory": "261016_GE/Fly1/001"})
    back = client.post("/api/users/select", json={"initials": "MD"}).json()
    assert back["settings"]["relative_directory"] == "261016_MD/Fly3/002"


def test_the_last_user_comes_back_at_the_next_launch(rig, tmp_path):
    config_dir, nas, _share = rig
    config = parse_config(find_config_file(config_dir))
    memory = users.UserMemory(last_user="MD")
    users.save_memory(config_dir, memory)
    controller = RecordingController(
        CameraSystem.pending(),
        RecordingSettings.from_config(config),
        config_dir=config_dir,
    )
    create_app(controller, config)
    assert controller.get_settings().user == "MD"
    assert (
        controller.get_settings().transfer_directory == f"{nas}/MD/BallPushing_Imaging"
    )
    controller.close()


def test_ready_checks_say_what_is_missing(client, rig):
    nas = rig[1]
    client.post("/api/users/select", json={"initials": "MD"})
    checks = client.get("/api/ready").json()["checks"]
    by_label = {c["label"]: c for c in checks}
    assert by_label["Transfer destination"]["status"] == "ok"
    assert by_label["Cameras"]["status"] in ("ok", "info", "warn")
    (nas / "MD" / "BallPushing_Imaging").rmdir()
    checks = client.get("/api/ready", params={"refresh": True}).json()["checks"]
    destination = {c["label"]: c for c in checks}["Transfer destination"]
    assert destination["status"] == "warn"
    assert "not reachable" in destination["detail"]


def test_users_cli_lists_and_adds(rig):
    config_dir, nas, share = rig
    result = runner.invoke(app, ["users", "list", str(config_dir)])
    assert result.exit_code == 0, result.output
    assert "MD  Matthias Durrieu" in result.output
    assert "not set up yet: GE, MA" in result.output
    result = runner.invoke(
        app, ["users", "add", str(config_dir), "MA", "--name", "M A"]
    )
    assert result.exit_code == 0, result.output
    assert f"transfer to {nas / 'MA'}" in result.output  # guessed
    config = parse_config(find_config_file(config_dir))
    assert config.users["MA"].plugins == {"twophoton": {"source": str(share / "MA")}}
    result = runner.invoke(app, ["users", "add", str(config_dir), "MA"])
    assert result.exit_code != 0


def test_the_summary_names_who_recorded(tmp_path):
    from octacam.recording_format import build_recording_summary

    settings = RecordingSettings(save_dir=str(tmp_path), user="MD")
    summary = build_recording_summary(settings, [], start_wall_ns=1, aborted=False)
    assert summary["user"] == "MD"
    assert json.dumps(summary)


def test_users_cli_needs_an_existing_rig(tmp_path):
    # A mistyped path used to start a new rig folder with only that user in it.
    for command in (["list"], ["add"]):
        args = ["users", *command, str(tmp_path / "typo")]
        result = runner.invoke(app, args + (["MD"] if command == ["add"] else []))
        assert result.exit_code == 2
    assert not (tmp_path / "typo").exists()


def test_saving_the_rig_config_keeps_its_users(rig):
    # The GUI's camera Save rewrites the whole file from its parsed copy.
    from octacam.config_writer import load_raw_config, write_config

    config_dir = rig[0]
    users.add_user(
        config_dir,
        "MA",
        transfer_directory="/nas/MA",
        plugins={"twophoton": {"source": "/share/MA"}},
    )
    write_config(config_dir, load_raw_config(config_dir))
    config = parse_config(find_config_file(config_dir))
    assert sorted(config.users) == ["MA", "MD"]
    assert config.users["MA"].plugins == {"twophoton": {"source": "/share/MA"}}


@pytest.mark.parametrize("explicit", [False, True])
def test_headless_record_says_who_it_records_as(rig, monkeypatch, caplog, explicit):
    # Without --user it records as the last GUI user: a different person at
    # the keyboard must see whose folders the data goes to.
    import typer

    import octacam.cli.record as record_cli

    config_dir, nas, share = rig
    users.save_memory(config_dir, users.UserMemory(last_user="MD"))

    def no_rig(*args, **kwargs):
        raise typer.Exit(3)

    monkeypatch.setattr(record_cli, "open_rig", no_rig)
    monkeypatch.setattr("octacam.cli._setup_logging", lambda: None)
    caplog.set_level(logging.INFO, logger="octacam")
    argv = ["record", str(config_dir)] + (["--user", "MD"] if explicit else [])
    result = runner.invoke(app, argv)
    assert result.exit_code == 3, result.output
    (said,) = [r for r in caplog.records if "Recording as MD" in r.getMessage()]
    assert said.levelno == (logging.INFO if explicit else logging.WARNING)
    message = said.getMessage()
    assert "Matthias Durrieu" in message
    assert f"transfer to {nas / 'MD' / 'BallPushing_Imaging'}" in message
    assert f"twophoton source {share / 'MD'}" in message
    assert ("the last user on this machine" in message) is not explicit


def test_headless_record_keeps_an_explicit_transfer_directory(
    rig, monkeypatch, caplog, tmp_path
):
    import typer

    import octacam.cli.record as record_cli

    config_dir, _nas, _ = rig

    def no_rig(*args, **kwargs):
        raise typer.Exit(3)

    monkeypatch.setattr(record_cli, "open_rig", no_rig)
    monkeypatch.setattr("octacam.cli._setup_logging", lambda: None)
    caplog.set_level(logging.INFO, logger="octacam")
    test_dest = tmp_path / "test-dest"
    argv = ["record", str(config_dir), "--user", "MD"]
    argv += ["--set", f"transfer.directory={test_dest}"]
    result = runner.invoke(app, argv)
    assert result.exit_code == 3, result.output
    (said,) = [r for r in caplog.records if "Recording as MD" in r.getMessage()]
    assert f"transfer to {test_dest}," in said.getMessage()


def test_the_gui_keeps_an_explicit_transfer_directory(rig, tmp_path):
    config_dir, _nas, _share = rig
    test_dest = str(tmp_path / "test-dest")
    sets = [f"transfer.directory={test_dest}"]
    config = apply_overrides(parse_config(find_config_file(config_dir)), sets)
    controller = RecordingController(
        CameraSystem.pending(),
        RecordingSettings.from_config(config),
        config_dir=config_dir,
    )
    application = create_app(controller, config, user="MD", sets=sets)
    with TestClient(application) as test_client:
        assert controller.get_settings().user == "MD"
        assert controller.get_settings().transfer_directory == test_dest
        picked = test_client.post("/api/users/select", json={"initials": "MD"})
        assert picked.json()["settings"]["transfer_directory"] == test_dest
    controller.close()


def test_a_hung_nas_does_not_stall_the_user_list(client, monkeypatch):
    # Tommy's review: the cache bounded how often the scan ran, not whether a
    # request waited on it; a hung CIFS mount blocked one request every 20 s.
    import octacam.web.users as web_users

    monkeypatch.setattr(web_users, "DISCOVER_WAIT_S", 0.2)
    release = threading.Event()

    def hung(_users):
        release.wait(10)
        return ["ZZ"]

    monkeypatch.setattr(users, "discover_initials", hung)
    started = time.monotonic()
    listing = client.get("/api/users").json()
    assert time.monotonic() - started < 2.0
    assert listing["discovered"] == []  # no scan finished yet
    release.set()
    wait_until(lambda: client.get("/api/users").json()["discovered"] == ["ZZ"])


@pytest.fixture
def hung(monkeypatch):
    """The folders that do not answer: add one to the set to hang it. All answer
    again at the end.
    """
    folders: set[str] = set()
    release = threading.Event()
    calls: list[str] = []
    answer = users.path_status

    def path_status(path):
        calls.append(path)
        if path in folders:
            release.wait(30)
        return answer(path)

    monkeypatch.setattr(users, "path_status", path_status)
    yield SimpleNamespace(folders=folders, release=release, calls=calls)
    release.set()


def _check_of(client, label, **params) -> dict:
    answer = client.get("/api/ready", params=params).json()
    return next(c for c in answer["checks"] if c["label"] == label)


def test_a_hung_share_is_named_and_holds_neither_a_request_nor_the_others(
    client, rig, hung, monkeypatch
):
    import octacam.web.users as web_users

    monkeypatch.setattr(web_users, "CHECK_WAIT_S", 0.2)
    monkeypatch.setattr(web_users, "HUNG_AFTER_S", 0.5)
    destination = str(rig[1] / "MD" / "BallPushing_Imaging")
    hung.folders.add(destination)
    client.post("/api/users/select", json={"initials": "MD"})
    began = time.monotonic()
    answer = client.get("/api/ready").json()
    assert answer["pending"]
    assert _check_of(client, "Recording disk")["status"] in ("ok", "warn")
    for _ in range(3):  # each asked anew: still one thread for the folder
        client.get("/api/ready", params={"refresh": True})
    assert time.monotonic() - began < 5.0
    assert hung.calls.count(destination) == 1
    time.sleep(0.3)
    check = _check_of(client, "Transfer destination")
    assert check["status"] == "warn" and "no answer" in check["detail"]

    # Another folder is not kept waiting by the one that hangs.
    client.put("/api/settings", json={"transfer_directory": str(rig[1])})
    hung.release.set()
    wait_until(lambda: _check_of(client, "Transfer destination")["status"] == "ok")


def test_a_hung_plugin_check_does_not_hold_the_strip(client, monkeypatch):
    import octacam.web.users as web_users
    from octacam import plugins as plugins_mod

    monkeypatch.setattr(web_users, "CHECK_WAIT_S", 0.2)
    release = threading.Event()

    class Hung:
        @staticmethod
        def doctor(_options, _config, _config_dir):
            release.wait(10)
            return [("ok", "fine")]

    monkeypatch.setattr(plugins_mod, "plugin_class", lambda _name: Hung)
    config = client.app.state.app_state.config
    monkeypatch.setattr(config, "plugins", [PluginConfig(name="twophoton")])
    began = time.monotonic()
    answer = client.get("/api/ready").json()
    assert time.monotonic() - began < 3.0
    release.set()
    assert answer["pending"]
    wait_until(lambda: not client.get("/api/ready").json()["pending"])


def test_a_folder_the_operator_asks_about_gets_an_answer_from_a_hung_share(
    client, rig, hung, monkeypatch
):
    from octacam.web import background

    monkeypatch.setattr(background, "ANSWER_WAIT_S", 0.2)
    hung.folders.add(str(rig[1]))
    reply = client.get("/api/paths/status", params={"path": str(rig[1])})
    assert reply.status_code == 504
    assert "does not answer" in reply.json()["detail"]


def test_the_strip_judges_a_folder_as_the_start_does(client, tmp_path):
    # Created with its parents at the start.
    client.put("/api/settings", json={"record_directory": str(tmp_path / "a/b/c")})
    assert _check_of(client, "Recording disk")["status"] in ("ok", "warn")
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    client.put("/api/settings", json={"record_directory": str(locked / "x")})
    assert _check_of(client, "Recording disk")["status"] == "error"


def _launch(config_dir, user=None):
    config = parse_config(find_config_file(config_dir))
    controller = RecordingController(
        CameraSystem.pending(),
        RecordingSettings.from_config(config),
        config_dir=config_dir,
    )
    return controller, create_app(controller, config, user=user)


def test_a_folder_name_is_kept_for_its_day_only(rig, monkeypatch):
    config_dir = rig[0]
    path = find_config_file(config_dir)
    path.write_text(
        path.read_text().replace(
            "fps = 100", 'fps = 100\nrelative_directory = "template/Fly1/001"'
        )
        + '\n[users.GE]\nname = "G"\n'
    )
    monkeypatch.setattr(users, "today", lambda: "2026-12-25")

    def folder(controller) -> str:
        return controller.get_settings().relative_directory

    controller, application = _launch(config_dir)
    with TestClient(application) as client:

        def choose(initials) -> str:
            reply = client.post("/api/users/select", json={"initials": initials})
            return reply.json()["settings"]["relative_directory"]

        client.put("/api/settings", json={"relative_directory": "nobody/Fly9/001"})
        # A first choice starts from the config, not in the last person's folder.
        assert choose("MD") == "template/Fly1/001"
        client.put("/api/settings", json={"relative_directory": "md/Fly3/002"})
        assert choose("GE") == "template/Fly1/001"
        assert choose("MD") == "md/Fly3/002"
        assert choose("") == "nobody/Fly9/001"
        choose("MD")
        # As the take counter does it, with nobody choosing a user afterwards.
        client.app.state.app_state.controller.update_settings(
            relative_directory="md/Fly3/003"
        )
    controller.close()

    controller, _ = _launch(config_dir)  # the same day: where MD was
    assert folder(controller) == "md/Fly3/003"
    controller.close()
    monkeypatch.setattr(users, "today", lambda: "2026-12-26")
    controller, _ = _launch(config_dir)
    assert controller.get_settings().user == "MD"
    assert folder(controller) == "template/Fly1/001"
    controller.close()


def test_a_session_past_midnight_does_not_come_back_the_next_morning(rig, monkeypatch):
    config_dir = rig[0]
    path = find_config_file(config_dir)
    path.write_text(
        path.read_text().replace(
            "fps = 100", 'fps = 100\nrelative_directory = "261227_exp/Fly1/001"'
        )
    )

    def record_until(name, *later):
        """The names the takes and edits before and after midnight remember."""
        monkeypatch.setattr(users, "today", lambda: "2026-12-26")
        controller, application = _launch(config_dir, user="MD")
        state = application.state.app_state
        for step in (name, None, *later):
            if step is None:
                monkeypatch.setattr(users, "today", lambda: "2026-12-27")
                continue
            controller.update_settings(relative_directory=step)
            state.remember_folder()
        controller.close()
        controller, _ = _launch(config_dir)
        controller.close()
        return controller.get_settings().relative_directory

    fresh = "261227_exp/Fly1/001"
    # Its takes go on after midnight, and so does the next fly in the dated folder.
    assert record_until("261226_exp/Fly1/001", "261226_exp/Fly1/002") == fresh
    assert record_until("exp/Fly1/001", "exp/Fly1/002", "exp/Fly1/003") == fresh
    assert record_until("261226_exp/Fly1/001", "261226_exp/Fly2/001") == fresh
    # A new folder is today's.
    assert record_until("exp/Fly1/001", "exp/Fly2/001") == "exp/Fly2/001"


def test_choosing_a_user_keeps_an_explicit_folder(rig, tmp_path):
    config_dir = rig[0]
    config = parse_config(find_config_file(config_dir))
    sets = ["record.relative_directory=pilot/001"]
    pinned = apply_overrides(config, sets)
    controller = RecordingController(
        CameraSystem.pending(),
        RecordingSettings.from_config(pinned),
        config_dir=config_dir,
    )
    application = create_app(controller, pinned, sets=sets)
    with TestClient(application) as client:
        client.put("/api/settings", json={"relative_directory": "pilot/002"})
        client.post("/api/users/select", json={"initials": "MD"})
        assert controller.get_settings().relative_directory == "pilot/002"
        client.put("/api/settings", json={"save_dir": str(tmp_path / "mine")})
        client.app.state.app_state.sets = ()
        client.post("/api/users/select", json={"initials": ""})
        assert controller.get_settings().save_dir == str(tmp_path / "mine")
    controller.close()


def test_another_user_starts_at_the_first_free_take(rig, tmp_path):
    data = tmp_path / "data"
    (data / "Fly1" / "001").mkdir(parents=True)
    (data / "Fly1" / "001" / "camera.mp4").touch()
    config = apply_overrides(
        parse_config(find_config_file(rig[0])),
        [f"record.directory={data}", "record.relative_directory=Fly1/001"],
    )
    controller = RecordingController(
        CameraSystem.pending(), RecordingSettings.from_config(config), config_dir=rig[0]
    )
    with TestClient(create_app(controller, config)) as client:
        picked = client.post("/api/users/select", json={"initials": "MD"}).json()
    controller.close()
    assert picked["settings"]["save_dir"] == f"{data}/Fly1/002"


def test_a_save_keeps_the_sessions_set_overrides(rig):
    config_file = find_config_file(rig[0])
    sets = ["gui.display_refresh_interval_ms=200"]
    config = apply_overrides(parse_config(config_file), sets)
    controller = RecordingController(
        CameraSystem.pending(), RecordingSettings.from_config(config), config_dir=rig[0]
    )
    state = create_app(controller, config, sets=sets).state.app_state
    state.adopt_config(state.raw_config)
    controller.close()
    assert state.config.gui.display_refresh_interval_ms == 200
