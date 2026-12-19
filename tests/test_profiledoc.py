"""The document the user owns.

The promise is that editing it means something. A deleted line must not come
back at the next scan, and a corrected line must not be overwritten. Both
are easy to break and neither breaks loudly — a scan would simply restore
what the user removed, and they would only notice by reading the file again.
"""

from __future__ import annotations

from jarvis.profiledoc import ProfileDocument


def _round_trip(doc: ProfileDocument) -> ProfileDocument:
    """Through the file format and back, as a real edit cycle goes.

    `existed` is set because this stands in for reading a file that is
    there — the distinction `parse` cannot make on its own, and the one
    whose absence tombstoned the user's name.
    """
    out = ProfileDocument.parse(doc.render())
    out.existed = True
    return out


def test_a_deleted_line_stays_deleted():
    """The whole point of the document."""
    first = ProfileDocument().merge({"identity.name": "Ada",
                                     "project.taxes": "Python"})
    written = dict(first.facts)

    # The user opens the file and deletes the project line.
    edited = _round_trip(first)
    del edited.facts["project.taxes"]

    # A later scan finds it again.
    after = edited.merge({"identity.name": "Ada", "project.taxes": "Python"},
                         written=written)

    assert "project.taxes" not in after.facts, "a deleted fact came back"
    assert "project.taxes" in after.tombstones


def test_a_tombstone_survives_the_file_format():
    doc = ProfileDocument(facts={"a": "1"}, tombstones={"secret.thing"})
    assert _round_trip(doc).tombstones == {"secret.thing"}


def test_deleting_the_tombstone_lets_the_fact_return():
    """Documented escape hatch: the user can change their mind."""
    doc = ProfileDocument(tombstones={"project.taxes"})
    assert "project.taxes" not in doc.merge({"project.taxes": "Python"}).facts

    doc.tombstones.clear()
    assert doc.merge({"project.taxes": "Python"}).facts["project.taxes"] == "Python"


def test_a_corrected_value_is_not_overwritten_by_a_scan():
    first = ProfileDocument().merge({"identity.name": "Sivar673"})
    written = dict(first.facts)

    edited = _round_trip(first)
    edited.facts["identity.name"] = "Rithish"          # the user corrects it

    after = edited.merge({"identity.name": "Sivar673"}, written=written)
    assert after.facts["identity.name"] == "Rithish"


def test_new_discoveries_still_arrive():
    """Honouring edits must not freeze the profile."""
    first = ProfileDocument().merge({"a": "1"})
    after = first.merge({"a": "1", "b": "2"}, written=dict(first.facts))
    assert after.facts["b"] == "2"


def test_notes_the_user_writes_survive_a_scan():
    doc = ProfileDocument.parse(
        "## What Jarvis knows\n\n- a = 1\nI commute by train.\n")
    assert "I commute by train." in doc.notes
    after = doc.merge({"a": "1"}, written={"a": "1"})
    assert "I commute by train." in after.render()


def test_an_unparseable_line_is_not_treated_as_a_deletion():
    """Forgiving parsing: a stray line must not silently tombstone a fact."""
    doc = ProfileDocument.parse(
        "## What Jarvis knows\n\n- a = 1\n- this line is malformed\n")
    assert doc.facts == {"a": "1"}
    assert doc.tombstones == set()


def test_the_prompt_sees_the_document_not_the_scan():
    doc = ProfileDocument(facts={"b": "2", "a": "1"})
    assert doc.for_prompt() == "a = 1\nb = 2"


def test_a_missing_file_is_an_empty_document(tmp_path):
    doc = ProfileDocument.read(tmp_path / "nope.md")
    assert doc.facts == {} and doc.tombstones == set()


def test_the_document_tells_the_user_what_it_is(tmp_path):
    path = ProfileDocument(facts={"a": "1"}).write(tmp_path / "profile.md")
    text = path.read_text()
    assert "Delete any line" in text
    assert "will not put it back" in text


def test_a_deep_scan_gives_each_project_its_own_deletable_line(tmp_path):
    """A truncated summary is not something a user can act on."""
    from jarvis.profile import scan

    for name in ("alpha", "beta", "gamma"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "package.json").write_text("{}")

    result = scan(home=tmp_path, budget=10.0, deep=True)
    keys = {f.key for f in result.facts}
    assert {"project.alpha", "project.beta", "project.gamma"} <= keys


def test_an_absent_document_is_not_a_deletion_of_everything(tmp_path):
    """The bug that tombstoned the user's own name.

    A first scan beside an existing JSON record found no document, read
    that as "the user deleted all 23 facts", and buried identity, machine
    and toolchains under `## Removed by you` while reporting success. Unit
    tests missed it because every one of them round-tripped through the
    file format first, which always produces a document that existed.
    """
    absent = ProfileDocument.read(tmp_path / "nothing.md")
    assert absent.existed is False

    merged = absent.merge({"identity.name": "Ada"},
                          written={"identity.name": "Ada",
                                   "machine.os": "Darwin"})
    assert merged.tombstones == set(), "an absent file was read as a deletion"
    assert merged.facts["identity.name"] == "Ada"


def test_an_emptied_document_is_a_deletion(tmp_path):
    """The other side of the same distinction: emptying it does mean that."""
    path = ProfileDocument(facts={"a": "1"}).write(tmp_path / "profile.md")
    emptied = ProfileDocument.parse("## What Jarvis knows\n\n")
    emptied.existed = True
    assert emptied.merge({"a": "1"}, written={"a": "1"}).tombstones == {"a"}
    assert path.exists()
