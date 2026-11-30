"""A host tool that is a skill of its own (``fn.skill``): its folder in the skills directory,
SKILL.md and the script that calls it; the folder goes when the tool does, and what isn't
the host's is left alone."""
import json
import subprocess
import sys

import yaml

from agentd import ptc

SCHEMA = {"type": "function", "function": {
    "name": "play_house", "description": "Play a playlist on the house speakers.\nBy name.",
    "parameters": {"type": "object", "required": ["playlist"], "properties": {
        "playlist": {"type": "string", "description": "Which playlist: 100% by name"},
        "shuffle": {"type": "boolean", "default": True},
        "volume": {"type": "integer", "minimum": 0, "maximum": 100, "default": 30},
        "sort": {"type": "string", "enum": ["date", "match"]}}}}}


def _run(skills, *args):
    (skills / "lib").mkdir(exist_ok=True)
    (skills / "lib" / "__init__.py").write_text("")
    (skills / "lib" / "tools.py").write_text(
        "def play_house(**kw):\n    return {'error': 'no such playlist'} if kw['playlist'] == 'none' else {'got': kw}\n")
    return subprocess.run([sys.executable, str(skills / "play-house" / "scripts" / "play_house.py"), *args],
                          env={"PYTHONPATH": str(skills)}, capture_output=True, text=True)


def test_a_host_skill_has_its_folder(tmp_path):
    (tmp_path / "local" / "scripts").mkdir(parents=True)
    (tmp_path / "local" / "scripts" / "play_house_example.py").write_text("from before")
    skill = {"name": "play-house", "notes": "It asks the user each time.",
             "files": {"approved/run.py": "def run(): ...\n", "../out.py": "x", "scripts/more.py": "x", "SKILL.md": "x"}}
    assert ptc._setup_host_skill(tmp_path, "play_house", SCHEMA, skill) == "play-house"
    assert sorted(str(f.relative_to(tmp_path / "play-house")) for f in (tmp_path / "play-house").rglob("*") if f.is_file()) \
        == [".host-skill", "SKILL.md", "approved/run.py", "scripts/play_house.py"], "its files, and only inside it"
    assert not (tmp_path / "out.py").exists()
    approved = tmp_path / "play-house" / "approved" / "run.py"
    assert approved.stat().st_mode & 0o777 == 0o444, "the host's to write: read-only in the sandbox"
    approved.chmod(0o644)
    approved.write_text("def run(): 'edited in the sandbox'\n")
    assert ptc._setup_host_skill(tmp_path, "play_house", SCHEMA, skill) == "play-house"
    assert approved.read_text() == "def run(): ...\n" and approved.stat().st_mode & 0o777 == 0o444, "and written again"
    md = (tmp_path / "play-house" / "SKILL.md").read_text()
    assert yaml.safe_load(md[3:md.find("---", 3)]) == {
        "name": "play-house", "description": "Play a playlist on the house speakers. By name."}
    assert "skills run play-house play_house.py --playlist" in md and "It asks the user each time." in md
    assert "`--volume` (integer, default 30, at least 0, at most 100)" in md
    assert not (tmp_path / "local" / "scripts" / "play_house_example.py").exists(), "it's no longer one of local's"

    out = _run(tmp_path, "--playlist", "Dinner", "--no-shuffle", "--volume", "20")
    assert out.returncode == 0 and json.loads(out.stdout) == {
        "got": {"playlist": "Dinner", "shuffle": False, "volume": 20}}, out.stderr
    assert _run(tmp_path, "--playlist", "none").returncode == 1, "an error is the script's exit code"
    assert _run(tmp_path).returncode == 2 and "100% by name" in _run(tmp_path, "--help").stdout
    assert _run(tmp_path, "--playlist", "x", "--sort", "size").returncode == 2

    # written again only when it changed; gone with the tool, but for what was put there
    before = (tmp_path / "play-house" / "SKILL.md").stat().st_mtime_ns
    ptc._setup_host_skill(tmp_path, "play_house", SCHEMA, skill)
    assert (tmp_path / "play-house" / "SKILL.md").stat().st_mtime_ns == before
    ptc._clear_host_skills(tmp_path, {"play-house"})
    assert (tmp_path / "play-house" / "SKILL.md").exists()
    ptc._setup_host_skill(tmp_path, "play_house", SCHEMA, {"name": "play-house"})
    assert not (tmp_path / "play-house" / "approved" / "run.py").exists(), "a file it no longer has"
    ptc._setup_host_skill(tmp_path, "play_house", SCHEMA, skill)
    ptc._clear_host_skills(tmp_path, set())
    assert not (tmp_path / "play-house").exists()
    ptc._setup_host_skill(tmp_path, "play_house", SCHEMA, skill)
    (tmp_path / "play-house" / "notes.md").write_text("hers")
    ptc._clear_host_skills(tmp_path, set())
    assert [p.name for p in (tmp_path / "play-house").iterdir()] == ["notes.md"]


def test_a_folder_that_isnt_the_hosts_is_left_alone(tmp_path):
    (tmp_path / "sauna").mkdir()
    (tmp_path / "sauna" / "SKILL.md").write_text("hers")
    for name in ("sauna", "local", "lib", "../out", ""):
        assert ptc._setup_host_skill(tmp_path, "play_house", SCHEMA, {"name": name}) == (None if name else "play_house")
    assert (tmp_path / "sauna" / "SKILL.md").read_text() == "hers"
    ptc._clear_host_skills(tmp_path, set())
    assert (tmp_path / "sauna" / "SKILL.md").read_text() == "hers" and not (tmp_path / "play_house").exists()


def test_the_example_of_a_tool_thats_gone_goes(tmp_path):
    scripts = tmp_path / "local" / "scripts"
    ptc._setup_skill_dir(tmp_path / "local", "local", {"play_house": SCHEMA, "old_name": SCHEMA})
    (scripts / "mine_example.py").write_text("print('written here, not generated')\n")
    ptc._setup_skill_dir(tmp_path / "local", "local", {"play_house": SCHEMA})
    assert sorted(f.name for f in scripts.iterdir()) == ["mine_example.py", "play_house_example.py"]
