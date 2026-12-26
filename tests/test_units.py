import asyncio
import json

import numpy as np
import pytest

from voice_agent.ami import encode_action
from voice_agent.audio import Resampler
from voice_agent.audiosocket import Kind, encode, read_frame
from voice_agent.catalog import Catalog
from voice_agent.config import Settings
from voice_agent.sentences import SentenceSplitter

from .conftest import ROOT


@pytest.fixture(scope="module")
def catalog():
    return Catalog.load(ROOT / "data/catalog.json")


async def test_frames_survive_the_wire_and_truncation_ends_the_stream():
    reader = asyncio.StreamReader()
    reader.feed_data(encode(Kind.AUDIO, b"\x01\x02") + encode(Kind.HANGUP) + b"\x10\x00\x05ab")
    reader.feed_eof()
    assert await read_frame(reader) == (Kind.AUDIO, b"\x01\x02")
    assert await read_frame(reader) == (Kind.HANGUP, b"")
    assert await read_frame(reader) is None


def test_sentences_are_cut_as_soon_as_they_are_complete():
    splitter = SentenceSplitter()
    assert splitter.feed("It costs 3.5 euros. Any") == ["It costs 3.5 euros."]
    assert splitter.feed("thing else? See example.com") == ["Anything else?"]
    assert splitter.flush() == ["See example.com"]
    assert splitter.flush() == []


def test_abbreviations_do_not_end_a_sentence():
    assert SentenceSplitter().feed("Ask Dr. Berg. Then ") == ["Ask Dr. Berg."]


@pytest.mark.parametrize("size", [1, 7, 320, 4801])
def test_resampling_does_not_depend_on_chunk_borders(size):
    pcm = (np.sin(np.arange(24000) / 20) * 8000).astype(np.int16).tobytes()
    whole = Resampler(24000, 8000).feed(pcm, last=True)
    chunked = Resampler(24000, 8000)
    parts = [chunked.feed(pcm[i : i + size]) for i in range(0, len(pcm), size)]
    joined = b"".join(parts) + chunked.feed(b"", last=True)
    assert len(joined) == len(whole) == 16000
    difference = np.frombuffer(joined, np.int16).astype(int) - np.frombuffer(whole, np.int16)
    assert np.abs(difference).max() <= 2


@pytest.mark.parametrize(
    ("query", "name"),
    [
        ("gravel bike", "Aurora Gravel Bike"),
        ("helmt", "Trygg Helmet"),
        ("гірський велосипед", "Skog Trail Mountain Bike"),
    ],
)
def test_catalog_forgives_typos_and_understands_aliases(catalog, query, name):
    assert catalog.search(query)[0]["name"] == name


def test_catalog_returns_nothing_for_unrelated_queries(catalog):
    assert catalog.search("pizza") == []


@pytest.mark.parametrize("arguments", ["not json", "{}", "[]"])
def test_bad_tool_arguments_are_reported_not_raised(catalog, arguments):
    assert "error" in json.loads(catalog.run_tool("search_catalog", arguments))


def test_ami_fields_cannot_smuggle_a_second_action():
    with pytest.raises(ValueError, match="line break"):
        encode_action({"Channel": "Local/1\r\n\r\nAction: Command"})


def test_server_refuses_to_start_without_an_api_key():
    with pytest.raises(SystemExit, match="API_KEY"):
        Settings(_env_file=None, api_key="").check()
