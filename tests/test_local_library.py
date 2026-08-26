from core.local_library import LocalMusicLibrary


def test_library_persists_and_searches_uploaded_song(tmp_path):
    library = LocalMusicLibrary(tmp_path)
    staging = library.create_staging_path(".mp3")
    staging.write_bytes(b"ID3-test-audio")

    song = library.add_song(
        name="Grand Blue",
        artist="湘南乃風",
        original_name="grand-blue.mp3",
        staging_path=staging,
        extension=".mp3",
        size_bytes=14,
    )

    reloaded = LocalMusicLibrary(tmp_path)
    result = reloaded.search("grand 湘南")
    assert result[0]["id"] == song["id"]
    assert result[0]["source"] == "library"
    assert result[0]["path"].endswith(".mp3")


def test_library_rejects_non_audio_extension(tmp_path):
    library = LocalMusicLibrary(tmp_path)

    assert library.validate_extension("payload.exe") == ""
