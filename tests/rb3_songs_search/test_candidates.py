"""What a saved RhythmVerse response becomes."""
import pytest


@pytest.fixture
def ps3(make, load):
    client, _ = make(rb3ps3=load("ps3_list.json"))
    return {c["title"]: c for c in client.search("x")}


@pytest.fixture
def xbox(make, load):
    client, _ = make(rb3ps3=load("empty.json"), rb3=load("rb3_alice_in_chains.json"))
    return {c["title"]: c for c in client.search("x")}


def edited(load, name="ps3_list.json", index=0, **fields):
    data = load(name)
    song = data["data"]["songs"][index]
    song["file"].update(fields)
    data["data"]["songs"] = [song]
    return data


def test_a_ps3_candidate_is_complete(ps3):
    every = ["easy", "medium", "hard", "expert"]
    assert ps3["Non-Entity (Live)"] == {
        "candidate_id": "6e15d7481c8b462490fd700cdefd606e",
        "title": "Non-Entity (Live)",
        "artist": "Nine Inch Nails",
        "charter": "Example Charter 1",
        "instruments": {
            "drums": {"tier": 4, "difficulties": every},
            "vocals": {"tier": 3, "difficulties": every},
            "keys": {"tier": 4, "difficulties": every},
            "prokeys": {"tier": 4, "difficulties": every},
        },
        "pitched_vocals": True,
        "vocal_parts": 1,
        "pro_drums": None,
        "audio_type": "multitrack",
        "multitrack": True,
        "downloads": 13,
        "format": "rb3ps3",
        "has_ps3_pkg": True,
        "file_name": "NonEntity-Live-RB3DX-EU-1.0.pkg",
        "source_page": "https://rhythmverse.co/songfile/6e15d7481c8b462490fd700cdefd606e",
        "download_url": "https://rhythmverse.co/download_file/example-charter-1/"
                        "6e15d7481c8b462490fd700cdefd606e/NonEntity-Live-RB3DX-EU-1.0.pkg",
        "updated_at": "2026-12-20",
    }


def test_unpitched_vocals_are_reported(ps3):
    song = ps3["The Very First Christmas"]
    assert song["pitched_vocals"] is False and song["multitrack"] is False


def test_an_instrument_without_difficulty_data_has_unknown_difficulties(ps3):
    assert ps3["Don't Stop Dancing"]["instruments"]["drums"] == {"tier": 3, "difficulties": None}


def test_missing_chart_data_is_unknown_not_absent(ps3):
    song = ps3["It's Always Summer in Bikini Bottom"]
    assert song["instruments"] is None
    assert song["pitched_vocals"] is None
    assert song["audio_type"] is None and song["multitrack"] is None


def test_a_false_update_date_is_unknown(ps3):
    assert ps3["Die Young"]["updated_at"] is None


def test_spaces_in_a_relative_download_path_are_encoded(ps3):
    assert ps3["Don't Stop Dancing"]["download_url"].endswith(
        "/Creed%20-%20Dont%20Stop%20Dancing%20-%20PS3.pkg")


@pytest.mark.parametrize("raw, want", [
    ("/download_file/u/id/100% #1? é.pkg",
     "https://rhythmverse.co/download_file/u/id/100%25%20%231%3F%20%C3%A9.pkg"),
    ("https://example.com/a b.pkg?x=1&y=%20#k", "https://example.com/a%20b.pkg?x=1&y=%20#k"),
    ("//evil.example/x.pkg", None),
    ("javascript:alert(1)", None),
    ("", None),
    (None, None),
])
def test_download_urls_are_absolute_http_or_unknown(make, load, raw, want):
    client, _ = make(rb3ps3=edited(load, download_url=raw))
    assert client.search("x")[0]["download_url"] == want


def test_an_external_download_url_is_kept(ps3):
    assert ps3["Die Young"]["download_url"] == (
        "https://drive.google.com/file/d/EXAMPLE_DRIVE_ID/view?usp=drive_link")


@pytest.mark.parametrize("flag, want", [(0, None), (None, None), (1, True), ("1", True)])
def test_pro_drums_is_true_or_unknown(make, load, flag, want):
    client, _ = make(rb3ps3=edited(load, pro_drums=flag))
    assert client.search("x")[0]["pro_drums"] is want


def test_a_ps3_file_without_a_pkg_name_is_unknown(make, load):
    client, _ = make(rb3ps3=edited(load, file_name="song.zip"))
    assert client.search("x")[0]["has_ps3_pkg"] is None


def test_xbox_files_have_no_ps3_pkg(xbox):
    assert {c["has_ps3_pkg"] for c in xbox.values()} == {False}


def test_a_chart_without_vocals_is_not_pitched(xbox):
    assert "vocals" not in xbox["Again"]["instruments"]
    assert xbox["Again"]["pitched_vocals"] is False


def test_zero_vocal_parts_on_a_song_with_vocals_is_unknown(xbox):
    assert "vocals" in xbox["Rainier Fog"]["instruments"]
    assert xbox["Rainier Fog"]["vocal_parts"] is None


def test_an_expert_only_chart_lists_only_expert(xbox):
    assert xbox["Got Me Wrong"]["instruments"]["guitar"]["difficulties"] == ["expert"]


def test_charter_falls_back_to_the_user_slug(xbox):
    assert xbox["Got Me Wrong"]["charter"] == "example-charter-3"


def test_ids_that_are_not_hex_are_accepted(xbox):
    assert xbox["Got Me Wrong"]["candidate_id"] == "59297999406f17.68910854"


BAD_IDS = [None, "", "../../etc", "a b", "x" * 200]


@pytest.mark.parametrize("bad", BAD_IDS)
def test_a_record_without_a_usable_id_is_skipped(make, load, bad):
    data = load("ps3_list.json")
    data["data"]["songs"][0]["file"]["file_id"] = bad
    client, _ = make(rb3ps3=data)
    assert len(client.search("x")) == 4


def test_no_usable_id_at_all_is_an_error_not_an_empty_result(make, load, search):
    client, _ = make(rb3ps3=edited(load, file_id="1234567"), rb3=load("empty.json"))
    with pytest.raises(search.RhythmVerseError):
        client.search("x")


@pytest.mark.parametrize("field, value, key, want", [
    ("audio_type", [], "audio_type", None),
    ("audio_type", {}, "multitrack", None),
    ("downloads", float("inf"), "downloads", None),
    ("downloads", False, "downloads", None),
    ("downloads", "41", "downloads", 41),
    ("download_url", "/a/\ud800.pkg", "download_url", None),
    ("unpitched", False, "pitched_vocals", None),
    ("file_name", ["a.pkg"], "file_name", None),
    ("file_id", 123456789, "candidate_id", "123456789"),
    ("author", [], "charter", "example-charter-1"),
])
def test_oddly_typed_fields_become_unknown(make, load, field, value, key, want):
    client, _ = make(rb3ps3=edited(load, **{field: value}))
    assert client.search("x")[0][key] == want


@pytest.mark.parametrize("yes, no", [(1, 0), ("1", "0"), (True, False)])
def test_only_charted_difficulties_are_listed(make, load, yes, no):
    client, _ = make(rb3ps3=edited(load, difficulties={"drums": {"e": no, "h": no, "x": yes}}))
    assert client.search("x")[0]["instruments"]["drums"]["difficulties"] == ["expert"]


def test_a_tier_is_kept_when_the_difficulty_map_omits_the_instrument(make, load):
    client, _ = make(rb3ps3=edited(load, difficulties={"drums": {"x": 1}}, diff_prokeys=4))
    assert client.search("x")[0]["instruments"]["prokeys"] == {"tier": 4, "difficulties": None}


def test_vocal_parts_show_vocals_are_charted(make, load):
    client, _ = make(rb3ps3=edited(load, difficulties={"drums": {"x": 1}}, diff_vocals=None,
                                  vocal_parts_authored="2"))
    assert client.search("x")[0]["pitched_vocals"] is True


@pytest.mark.parametrize("raw, name, multitrack", [
    ("full", "multitrack", True), ("partial", "partial_multitrack", False),
    ("single", "single", False), ("karaoke", "karaoke", False), ("new-thing", None, None)])
def test_audio_types(make, load, raw, name, multitrack):
    client, _ = make(rb3ps3=edited(load, audio_type=raw))
    song = client.search("x")[0]
    assert (song["audio_type"], song["multitrack"]) == (name, multitrack)


def test_site_text_is_cut_and_made_valid(make, load):
    client, _ = make(rb3ps3=edited(load, file_title="T" * 5000, file_artist="A\ud800B", file_name="n" * 5000 + ".pkg",
                                  download_url="/" + "d" * 5000 + ".pkg"))
    song = client.search("x")[0]
    assert len(song["title"]) == 200 and song["artist"] == "A?B"
    assert len(song["file_name"]) == 200 and song["has_ps3_pkg"] is True
    assert song["download_url"] is None
