"""Comprehensive automated tests for Vice-Xtra features:
- PipeWire multi-track audio layering, app categorization, presets, SFX isolation
- Audio module Vice-SFX tagging & new tones (mic_muted, mic_unmuted, autoclip)
- Recorder layered GSR args, stream title metadata, mic DSP filters, real FFmpeg pass
- HotkeyListener Push-to-Talk (on_hold press/release)
- Auto-Clipping (CS2 & Dota 2 GSI state tracker, config generator, cooldown)
- Storage quota & auto-cleanup (size + age + favorite protection), ClipMetadataStore, AudioLibraryStore
- Editor upgrades (track Mute/Solo/Volume, Fade In/Out, Speed setpts/atempo, visual filters,
  Vertical 9:16 blur_bg & crop, GIF export, external audio asset) with real FFmpeg renders
- ShareServer new REST endpoints (audio tray, preset, waveform, favorite, tags, remix, gif,
  batch, audio-library upload, GSI, webcams, Discord multi-track mixdown)
- CachyOS KDE Plasma 6 Wayland (kscreen-doctor -j monitor & pointer display, install.sh / cachyos-setup.sh)
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import _sandbox  # noqa: F401
except ModuleNotFoundError:
    from tests import _sandbox  # noqa: F401

from vice import active_window, audio, pipewire, recorder
from vice.autoclip import GsiStateTracker, cs2_gsi_config_text
from vice.config import Config, OutputConfig, RecordingConfig, SharingConfig
from vice.editor import Source, build_export_cmd, validate_project
from vice.hotkey import HotkeyListener
from vice.media import probe_media
from vice.storage import AudioLibraryStore, ClipMetadataStore, select_clips_for_cleanup
from vice.webcam import build_webcam_overlay_filter


def _make_multitrack_clip(path: Path) -> None:
    """Create a short 1.5s video with 3 distinct audio tracks (Combined, Game, Discord)."""
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "color=size=160x90:rate=15:duration=1.5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=1.5",
            "-f", "lavfi", "-i", "sine=frequency=1320:duration=1.5",
            "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k",
            "-metadata:s:a:0", "title=Combined Mix",
            "-metadata:s:a:1", "title=Game Audio",
            "-metadata:s:a:2", "title=Discord / Voice",
            "-y", str(path),
        ],
        check=True,
        timeout=20,
    )


def _make_wav_file(path: Path, freq: int = 660, duration: float = 1.5) -> None:
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration}",
            "-c:a", "pcm_s16le", "-y", str(path),
        ],
        check=True,
        timeout=15,
    )


class PipeWireLayeringTests(unittest.TestCase):
    def test_categorize_app_isolates_discord_music_sfx_and_games(self) -> None:
        self.assertEqual(pipewire.categorize_app("Discord", "Discord"), "voice")
        self.assertEqual(pipewire.categorize_app("vesktop", "vesktop"), "voice")
        self.assertEqual(pipewire.categorize_app("TeamSpeak 3", "ts3client_linux_amd64"), "voice")
        self.assertEqual(pipewire.categorize_app("Spotify", "spotify"), "music")
        self.assertEqual(pipewire.categorize_app("Vice-SFX", "paplay", media_role="event"), "sfx")
        self.assertEqual(pipewire.categorize_app("Counter-Strike 2", "cs2"), "game")
        # User override always wins
        self.assertEqual(
            pipewire.categorize_app("Firefox", "firefox", user_overrides={"firefox": "music"}),
            "music",
        )

    def test_parse_sink_inputs_skips_vice_loopbacks(self) -> None:
        raw = [
            {
                "index": 10,
                "sink": 1,
                "corked": False,
                "properties": {
                    "application.name": "Vice-Router",
                    "vice.loopback": "1",
                },
            },
            {
                "index": 11,
                "sink": 1,
                "corked": False,
                "properties": {
                    "application.name": "WEBRTC VoiceEngine",
                    "application.process.binary": "vesktop",
                    "media.name": "Playback",
                },
            },
            {
                "index": 12,
                "sink": 1,
                "corked": False,
                "properties": {
                    "application.name": "cs2",
                    "application.process.binary": "cs2",
                },
            },
        ]
        parsed = pipewire.parse_sink_inputs(raw)
        self.assertEqual(len(parsed), 2)
        self.assertEqual([a["category"] for a in parsed], ["voice", "game"])

    def test_resolve_layered_tracks_pipewire_virtual_and_stream_safe_dmca(self) -> None:
        preset = pipewire.build_preset_layers("stream_safe")
        self.assertIsNotNone(preset)
        tracks = pipewire.resolve_layered_tracks(
            preset["audio_layers"],
            capture_audio=True,
            capture_microphone=True,
            mic_source="default_input",
            exclude_clip_sounds=True,
            mix_first=True,
            virtual_sinks={
                "game": "vice_layer_game",
                "voice": "vice_layer_voice",
                "music": "vice_layer_music",
            },
        )
        ids = [t["layer_id"] for t in tracks]
        self.assertEqual(ids, ["mix", "game", "voice", "mic", "music"])
        # Music is recorded on its own isolated track, but excluded from Track 0 Combined Mix!
        music_track = next(t for t in tracks if t["layer_id"] == "music")
        self.assertFalse(music_track["include_in_mix"])
        mix_track = tracks[0]
        self.assertTrue(mix_track["is_mix"])
        self.assertNotIn("vice_layer_music", mix_track["gsr_spec"])
        game_track = next(t for t in tracks if t["layer_id"] == "game")
        self.assertEqual(game_track["gsr_spec"], "device:vice_layer_game.monitor")

    def test_resolve_layered_tracks_gsr_native_fallback_avoids_conflict(self) -> None:
        preset = pipewire.build_preset_layers("medal_standard")
        tracks = pipewire.resolve_layered_tracks(
            preset["audio_layers"],
            capture_audio=True,
            capture_microphone=True,
            mic_source="default_input",
            exclude_clip_sounds=True,
            mix_first=True,
            virtual_sinks=None,
        )
        game = next(t for t in tracks if t["layer_id"] == "game")
        # Never combine default_output with app-inverse in GSR native fallback
        self.assertNotIn("default_output", game["gsr_spec"])
        self.assertTrue(game["gsr_spec"].startswith("app-inverse:"))

        # When only Game layer is active, exclude_clip_sounds excludes Vice-SFX cleanly
        game_only = pipewire.build_preset_layers("game_only")
        tracks_go = pipewire.resolve_layered_tracks(
            game_only["audio_layers"],
            capture_audio=True,
            capture_microphone=False,
            exclude_clip_sounds=True,
            mix_first=False,
            virtual_sinks=None,
        )
        self.assertEqual(tracks_go[0]["gsr_spec"], "app-inverse:Vice-SFX")


class AudioIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_play_tags_vice_sfx_and_uses_configured_device(self) -> None:
        audio.set_sfx_playback_device("alsa_output.pci-0000_00_1f.3.analog-stereo")
        try:
            captured: list[list[str]] = []

            class _FakeProc:
                returncode = 0

                async def communicate(self, _data=None):
                    return b"", b""

            async def _fake_exec(*args, **_kwargs):
                captured.append(list(args))
                return _FakeProc()

            with mock.patch("vice.audio._find_player", return_value="paplay"), \
                 mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_exec):
                await audio._play("mic_muted", 0.8)
            self.assertEqual(len(captured), 1)
            cmd = captured[0]
            self.assertIn("--client-name=Vice-SFX", cmd)
            self.assertIn("--property=application.name=Vice-SFX", cmd)
            self.assertNotIn("--property=media.role=event", cmd)
            self.assertIn("--device=alsa_output.pci-0000_00_1f.3.analog-stereo", cmd)

            pw_cmd = audio._player_cmd("/usr/bin/pw-play", Path("/tmp/test.wav"))
            self.assertIn("--props=application.name=Vice-SFX", pw_cmd)
            self.assertNotIn("--media-role=Notification", pw_cmd)
        finally:
            audio.set_sfx_playback_device(None)


class RecorderLayeredTests(unittest.TestCase):
    def tearDown(self) -> None:
        recorder.set_active_virtual_sinks({})

    def test_layered_gsr_args_and_mic_filters(self) -> None:
        preset = pipewire.build_preset_layers("medal_standard")
        rc = RecordingConfig(
            audio_layering_enabled=True,
            audio_layers=preset["audio_layers"],
            audio_tracks_mix_first=True,
            capture_audio=True,
            capture_microphone=True,
            mic_noise_gate=True,
            mic_noise_gate_threshold_db=-42.0,
            mic_highpass=True,
            mic_normalize=True,
            microphone_mono=True,
        )
        recorder.set_active_virtual_sinks({"game": "vice_layer_game", "voice": "vice_layer_voice"})
        args = recorder._gsr_audio_args(rc)
        # Track 0 Combined Mix + Game + Discord/Voice + Microphone = 4 -a pairs
        a_values = [args[i + 1] for i in range(0, len(args), 2) if args[i] == "-a"]
        self.assertEqual(len(a_values), 4)
        self.assertIn("device:vice_layer_game.monitor", a_values[0])
        self.assertIn("device:vice_layer_voice.monitor", a_values[0])
        self.assertEqual(a_values[1], "device:vice_layer_game.monitor")
        self.assertEqual(a_values[2], "device:vice_layer_voice.monitor")
        self.assertEqual(a_values[3], "default_input")

        mic_chain = recorder._mic_filter_chain(rc)
        self.assertIn("highpass=f=80", mic_chain)
        self.assertIn("agate=", mic_chain)
        self.assertIn("dynaudnorm", mic_chain)
        self.assertIn("pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1", mic_chain)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_real_ffmpeg_track_volume_pass_writes_stream_titles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "layered.mp4"
            _make_multitrack_clip(src)
            dst = root / "stamped.mp4"
            cmd = recorder._track_volume_cmd(
                src,
                dst,
                [
                    "device:vice_layer_game.monitor|device:vice_layer_voice.monitor",
                    "device:vice_layer_game.monitor",
                    "device:vice_layer_voice.monitor",
                ],
                True,
                [1.0, 0.8, 1.2],
                [("aac", 128000), ("aac", 128000), ("aac", 128000)],
                titles=["Combined Mix", "Game Audio", "Discord / Voice"],
                explicit_mix_members={1, 2},
            )
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)
            meta = asyncio.run(probe_media(dst))
            self.assertEqual(meta["audio_streams"], 3)
            self.assertEqual(
                [tr["title"] for tr in meta["audio_tracks"]],
                ["Combined Mix", "Game Audio", "Discord / Voice"],
            )


class HotkeyHoldTests(unittest.IsolatedAsyncioTestCase):
    async def test_on_hold_triggers_press_and_release_for_ptt(self) -> None:
        listener = HotkeyListener()
        events: list[str] = []

        async def on_down() -> None:
            events.append("down")

        async def on_up() -> None:
            events.append("up")

        listener.on_hold("KEY_V", on_down, on_up)
        await listener._handle_hold("KEY_V", True)
        # Repeated key-down while held must not double-fire
        await listener._handle_hold("KEY_V", True)
        await listener._handle_hold("KEY_V", False)
        await asyncio.sleep(0)
        self.assertEqual(events, ["down", "up"])


class AutoClipGsiTests(unittest.IsolatedAsyncioTestCase):
    async def test_cs2_gsi_config_and_multikill_detection(self) -> None:
        from vice.autoclip import AutoClipManager
        from vice.config import AutoClipConfig

        cfg_txt = cs2_gsi_config_text(port=8765, token="secret-tok")
        self.assertIn("http://127.0.0.1:8765/api/gsi", cfg_txt)
        self.assertIn("secret-tok", cfg_txt)

        ac_cfg = AutoClipConfig(
            enabled=True,
            gsi_enabled=True,
            gsi_token="secret-tok",
            gsi_clip_kills=False,
            gsi_clip_headshot=True,
            gsi_min_multikill=3,
            gsi_clip_ace=True,
            cooldown=0.0,
            clip_duration=25,
        )
        fired: list[tuple] = []

        async def on_trigger(dur, src, reason) -> None:
            fired.append((dur, src, reason))

        mgr = AutoClipManager(on_trigger)
        await mgr.sync(ac_cfg)

        # Token mismatch rejected
        ok, why = await mgr.handle_gsi({"auth": {"token": "wrong"}, "provider": {"appid": 730}})
        self.assertFalse(ok)
        self.assertEqual(why, "unauthorized")

        # Baseline 0 kills
        ok, _ = await mgr.handle_gsi({
            "auth": {"token": "secret-tok"},
            "provider": {"appid": 730},
            "player": {"state": {"round_kills": 0, "round_killhs": 0}},
        })
        self.assertFalse(ok)

        # Headshot kill!
        ok, reason = await mgr.handle_gsi({
            "auth": {"token": "secret-tok"},
            "provider": {"appid": 730},
            "player": {"state": {"round_kills": 1, "round_killhs": 1}},
        })
        self.assertTrue(ok)
        self.assertIn("Headshot", reason)

        # Triple kill!
        ok3, reason3 = await mgr.handle_gsi({
            "auth": {"token": "secret-tok"},
            "provider": {"appid": 730},
            "player": {"state": {"round_kills": 3, "round_killhs": 1}},
        })
        self.assertTrue(ok3)
        self.assertIn("3K", reason3)
        await asyncio.sleep(0.05)
        self.assertEqual(len(fired), 2)
        await mgr.stop()


class StorageAndWebcamTests(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_store_and_quota_protects_favorites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = ClipMetadataStore(root / "clip_meta.json")
            meta.set_favorite("clip_a", True)
            meta.set_tags("clip_a", ["Ace", "CS2", "ace"])
            self.assertTrue(meta.get("clip_a")["favorite"])
            self.assertEqual(meta.get("clip_a")["tags"], ["Ace", "CS2"])

            meta.on_clip_renamed("clip_a", "clip_a_renamed")
            self.assertIn("clip_a_renamed", meta.favorite_slugs())
            meta.on_clip_renamed("clip_a_renamed", "clip_a")

            # Create 3 clips (1 MiB each) with increasing mtime; clip_a is oldest & favorited
            p1 = root / "clip_a.mp4"
            p2 = root / "clip_b.mp4"
            p3 = root / "clip_c.mp4"
            for idx, p in enumerate((p1, p2, p3), start=1):
                p.write_bytes(b"x" * 1024 * 1024)
                os.utime(p, (1000 + idx * 10, 1000 + idx * 10))

            # Max quota ~2.1 MiB -> must delete 1 clip, skipping favorited clip_a -> deletes clip_b!
            to_del = select_clips_for_cleanup(
                {"clip_a": p1, "clip_b": p2, "clip_c": p3},
                max_storage_gb=2.1 / 1024.0,
                max_clip_age_days=0,
                protect_favorites=True,
                metadata=meta,
            )
            self.assertEqual(to_del, ["clip_b"])

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    async def test_audio_library_and_webcam_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = AudioLibraryStore(root / "audio_lib")
            wav = root / "bgm.wav"
            _make_wav_file(wav, duration=1.0)
            entry = await store.save_upload("My Track.wav", wav.read_bytes())
            self.assertTrue(entry["id"])
            self.assertGreater(entry["duration"], 0.5)
            self.assertEqual(len(await store.list_assets()), 1)
            self.assertTrue(store.delete(entry["id"]))
            self.assertEqual(len(await store.list_assets()), 0)

        vf = build_webcam_overlay_filter(
            "vbase", 1, "vout",
            canvas_w=1920, canvas_h=1080,
            position="bottom-right", size_pct=22, shape="circle", mirror=True,
        )
        self.assertIn("hflip", vf)
        self.assertIn("geq=", vf)
        self.assertIn("overlay=", vf)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class EditorUpgradesTests(unittest.TestCase):
    def test_speed_filters_solo_fade_vertical_9_16_and_gif_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip_path = root / "src.mp4"
            _make_multitrack_clip(clip_path)
            bgm_path = root / "bgm.wav"
            _make_wav_file(bgm_path, freq=520, duration=1.5)

            sources = {"src": Source(clip_path, 1.5, 160, 90, True, audio_streams=3)}
            audio_sources = {"bgm1": Source(bgm_path, 1.5, 0, 0, True, audio_streams=1)}
            raw = {
                "version": 1,
                "tracks": [
                    {"id": "T1", "type": "text", "label": "T1"},
                    {"id": "V1", "type": "video", "label": "V1"},
                    {"id": "A1", "type": "audio", "label": "Game Audio", "solo": True, "volume": 1.2},
                    {"id": "A2", "type": "audio", "label": "Discord", "muted": False},
                    {"id": "A3", "type": "audio", "label": "Music", "solo": True},
                ],
                "items": [
                    {
                        "id": "v1", "kind": "clip", "trackId": "V1", "clipId": "src",
                        "start": 0, "dur": 0.6, "offset": 0, "muted": True, "speed": 2.0,
                        "filters": {"brightness": 0.1, "contrast": 1.15, "saturation": 1.2, "zoom": 1.1},
                    },
                    {
                        "id": "a1", "kind": "audio", "trackId": "A1", "clipId": "src",
                        "start": 0, "dur": 0.6, "offset": 0, "audioStream": 1,
                        "volume": 1.0, "gain": 1.5, "fadeIn": 0.1, "fadeOut": 0.1,
                    },
                    {
                        "id": "a2", "kind": "audio", "trackId": "A2", "clipId": "src",
                        "start": 0, "dur": 0.6, "offset": 0, "audioStream": 2, "volume": 1.0,
                    },
                    {
                        "id": "a3", "kind": "audio", "trackId": "A3", "audioAssetId": "bgm1",
                        "start": 0, "dur": 0.6, "offset": 0, "volume": 0.5,
                    },
                ],
            }
            project, errors = validate_project(raw, sources, audio_sources=audio_sources)
            self.assertEqual(errors, [])

            # 9:16 Vertical blur_bg MP4 render
            out_vert = root / "vertical.mp4"
            cmd_vert = build_export_cmd(
                project, sources, out_vert,
                audio_sources=audio_sources,
                aspect_ratio="9:16", aspect_mode="blur_bg", output_format="mp4",
            )
            graph = cmd_vert[cmd_vert.index("-filter_complex") + 1]
            # Track A2 is NOT soloed so [0:a:2] must be excluded!
            self.assertNotIn("[0:a:2]", graph)
            self.assertIn("[0:a:1]", graph)
            self.assertIn("[1:a:0]", graph)  # external audio asset bgm1
            self.assertIn("afade=t=in", graph)
            self.assertIn("afade=t=out", graph)
            self.assertIn("boxblur=24:4", graph)
            subprocess.run(cmd_vert, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
            meta_vert = asyncio.run(probe_media(out_vert))
            self.assertEqual((meta_vert["width"], meta_vert["height"]), (1080, 1920))

            # Palette GIF export
            out_gif = root / "edit.gif"
            cmd_gif = build_export_cmd(
                project, sources, out_gif,
                audio_sources=audio_sources,
                output_format="gif",
            )
            subprocess.run(cmd_gif, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
            self.assertTrue(out_gif.exists() and out_gif.stat().st_size > 100)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class ShareServerXtraApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer
        from vice import share

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clip = self.root / "Vice_Clip_1.mp4"
        _make_multitrack_clip(self.clip)

        for target, val in (
            ("vice.share.PROXY_DIR", self.root / "proxies"),
            ("vice.share.THUMB_DIR", self.root / "thumbs"),
            ("vice.share.VIEWS_PATH", self.root / "views.json"),
            ("vice.playlists.PLAYLISTS_PATH", self.root / "playlists.json"),
            ("vice.editor.PROJECT_PATH", self.root / "project.json"),
            ("vice.storage.CLIP_META_PATH", self.root / "clip_meta.json"),
            ("vice.storage.AUDIO_LIBRARY_DIR", self.root / "audio_lib"),
        ):
            p = mock.patch(target, val)
            p.start()
            self.addCleanup(p.stop)

        cfg = Config(
            output=OutputConfig(directory=str(self.root)),
            sharing=SharingConfig(cloudflare_tunnel=False),
        )
        self.server = share.ShareServer(cfg)
        self.server._clips = {"Vice_Clip_1": self.clip}
        self.client = TestClient(TestServer(self.server._local_app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.addAsyncCleanup(self.server.stop)

    async def test_waveform_favorite_tags_remix_gif_gsi_and_audio_tray_endpoints(self) -> None:
        # 1. Audio tray + preset
        r = await self.client.get("/api/audio/tray")
        self.assertEqual(r.status, 200)
        tray = await r.json()
        self.assertIn("medal_standard", tray["presets"])

        # 2. Real waveform extraction
        r = await self.client.get("/api/clips/Vice_Clip_1/waveform/1?buckets=40")
        self.assertEqual(r.status, 200)
        wf = await r.json()
        self.assertEqual(len(wf["peaks"]), 40)
        self.assertGreater(max(wf["peaks"]), 0.5)

        # 3. Favorite & Tags
        r = await self.client.post("/api/clips/Vice_Clip_1/favorite", json={"favorite": True})
        self.assertEqual(r.status, 200)
        self.assertTrue((await r.json())["favorite"])

        r = await self.client.post("/api/clips/Vice_Clip_1/tags", json={"tags": ["Clutch", "CS2"], "notes": "Nice!"})
        self.assertEqual(r.status, 200)
        info = await (await self.client.get("/api/clips/Vice_Clip_1")).json()
        self.assertTrue(info["favorite"])
        self.assertEqual(info["tags"], ["Clutch", "CS2"])

        # 4. Multi-Track Remix (mute Discord track 2, keep Game track 1 -> save as copy)
        r = await self.client.post(
            "/api/clips/Vice_Clip_1/remix",
            json={
                "copy": True,
                "tracks": [
                    {"index": 1, "volume": 1.0, "muted": False},
                    {"index": 2, "volume": 1.0, "muted": True},
                ],
            },
        )
        self.assertEqual(r.status, 200)
        remixed = await r.json()
        self.assertTrue(remixed["ok"])
        self.assertIn("Vice_Clip_1-mix", remixed["slug"])

        # 5. GIF Export endpoint
        r = await self.client.post("/api/clips/Vice_Clip_1/gif", json={"start": 0, "end": 1.0, "fps": 10, "width": 320})
        self.assertEqual(r.status, 200)
        gif_res = await r.json()
        self.assertTrue(gif_res["ok"])
        self.assertTrue(Path(gif_res["path"]).exists())

        # 6. CS2 GSI config download
        r = await self.client.get("/api/autoclip/gsi-config")
        self.assertEqual(r.status, 200)
        self.assertIn("/api/gsi", await r.text())

        # 7. Batch favorite
        r = await self.client.post("/api/clips/batch", json={"action": "unfavorite", "slugs": ["Vice_Clip_1"]})
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["count"], 1)

        # 8. Audio Library upload + list + delete over HTTP
        from aiohttp import FormData
        wav_path = self.root / "upload_test.wav"
        _make_wav_file(wav_path, freq=660, duration=0.8)
        form = FormData()
        form.add_field("file", wav_path.read_bytes(), filename="upload_test.wav", content_type="audio/wav")
        r = await self.client.post("/api/audio-library/upload", data=form)
        self.assertEqual(r.status, 200)
        uploaded = await r.json()
        self.assertTrue(uploaded["ok"])
        asset_id = uploaded["asset"]["id"]
        r = await self.client.get("/api/audio-library")
        self.assertEqual(r.status, 200)
        self.assertTrue(any(a["id"] == asset_id for a in (await r.json())["assets"]))
        r = await self.client.delete(f"/api/audio-library/{asset_id}")
        self.assertEqual(r.status, 200)

        # 9. Storage cleanup + Auto-Clip status + GSI endpoint
        r = await self.client.post("/api/storage/cleanup")
        self.assertEqual(r.status, 200)
        self.assertTrue((await r.json())["ok"])
        r = await self.client.get("/api/autoclip/status")
        self.assertEqual(r.status, 200)
        r = await self.client.post("/api/gsi", json={"provider": {"appid": 730}})
        self.assertEqual(r.status, 200)

        # 10. Open Windows listing + Manual Capture Target API
        r = await self.client.get("/api/windows")
        self.assertEqual(r.status, 200)
        wdata = await r.json()
        self.assertIn("windows", wdata)
        self.assertIn("portal_supported", wdata)

        picked: list[dict] = []

        async def _fake_set_target(body: dict) -> dict:
            picked.append(body)
            return {"ok": True, "capture_target": {"mode": body["mode"], "title": body.get("title", "")}}

        self.server.set_capture_target_cb = _fake_set_target
        r = await self.client.post(
            "/api/capture-target",
            json={"mode": "window", "window_id": "{win-1}", "title": "Counter-Strike 2"},
        )
        self.assertEqual(r.status, 200)
        self.assertTrue((await r.json())["ok"])
        self.assertEqual(picked[0]["window_id"], "{win-1}")


class CachyOsIntegrationTests(unittest.TestCase):
    def test_kscreen_doctor_json_monitor_and_pointer_parsing(self) -> None:
        sample = """\x1b[0m{
          "outputs": [
            {
              "name": "DP-1",
              "enabled": true,
              "priority": 1,
              "pos": {"x": 0, "y": 0},
              "size": {"width": 2560, "height": 1440},
              "scale": 1.0
            },
            {
              "name": "HDMI-A-1",
              "enabled": true,
              "priority": 2,
              "pos": {"x": 2560, "y": 0},
              "size": {"width": 1920, "height": 1080},
              "scale": 1.0
            },
            {
              "name": "DP-2",
              "enabled": false,
              "pos": {"x": 0, "y": 0},
              "size": {"width": 1920, "height": 1080}
            }
          ]
        }"""
        monitors = active_window.parse_kscreen_monitors(sample)
        self.assertEqual([m["name"] for m in monitors], ["DP-1", "HDMI-A-1"])
        self.assertTrue(monitors[0]["primary"])
        self.assertEqual(active_window._monitor_at((3000, 500), monitors), "HDMI-A-1")
        self.assertEqual(active_window._monitor_at((1000, 500), monitors), "DP-1")

    def test_cachyos_packaging_prefers_official_repos(self) -> None:
        root = Path(__file__).resolve().parents[1]
        install_sh = (root / "install.sh").read_text()
        self.assertIn("if pacman_repo_has_package cloudflared", install_sh)
        self.assertIn("pipewire-pulse", install_sh)
        cachy_setup = (root / "cachyos-setup.sh").read_text()
        self.assertIn("gpu-screen-recorder", cachy_setup)
        self.assertIn("python-setuptools", cachy_setup)
        self.assertIn("medal_standard", cachy_setup)

    def test_native_pipewire_app_layering_isolates_with_zero_virtual_sinks(self) -> None:
        # Stream Safe preset without virtual sinks must isolate DMCA Music AND Vice-SFX cleanly
        preset = pipewire.build_preset_layers("stream_safe")
        tracks = pipewire.resolve_layered_tracks(
            preset["audio_layers"],
            capture_audio=True,
            capture_microphone=True,
            mic_source="default_input",
            exclude_clip_sounds=True,
            mix_first=True,
            virtual_sinks=None,
        )
        by_id = {t["layer_id"]: t for t in tracks}
        # Track 0 Combined Mix excludes Music + Vice-SFX and keeps Mic, never mixing app: & app-inverse:
        mix_spec = by_id["mix"]["gsr_spec"]
        self.assertNotIn("app:", mix_spec.replace("app-inverse:", ""))
        self.assertIn("app-inverse:spotify", mix_spec)
        self.assertIn("app-inverse:Vice-SFX", mix_spec)
        self.assertIn("default_input", mix_spec)
        # Game track excludes Discord + Music + Vice-SFX
        game_spec = by_id["game"]["gsr_spec"]
        self.assertIn("app-inverse:Discord", game_spec)
        self.assertIn("app-inverse:Vice-SFX", game_spec)
        self.assertLessEqual(len(game_spec.split("|")), 8)
        # Voice and Music capture their respective apps cleanly
        self.assertIn("app:Discord", by_id["voice"]["gsr_spec"])
        self.assertIn("app:spotify", by_id["music"]["gsr_spec"])

    def test_pipewire_virtual_sink_uses_double_quoted_description_and_cleanup(self) -> None:
        loaded_cmds: list[list[str]] = []

        def _fake_load(args: list[str]) -> int:
            loaded_cmds.append(list(args))
            return 100 + len(loaded_cmds)

        router = pipewire.PipeWireLayerRouter()
        preset = pipewire.build_preset_layers("medal_standard")
        with mock.patch("shutil.which", return_value="/usr/bin/pactl"), \
             mock.patch("vice.pipewire.get_default_hardware_sink", return_value="alsa_output.arctis"), \
             mock.patch.object(router, "_load_module", side_effect=_fake_load), \
             mock.patch.object(router, "route_active_apps", return_value=0), \
             mock.patch("vice.pipewire._write_module_registry"), \
             mock.patch("vice.pipewire._run_cmd", return_value=(0, "")):
            async def _go():
                ok = await router.start(preset["audio_layers"], exclude_clip_sounds=True)
                self.assertTrue(ok)
                await router.stop()
            asyncio.run(_go())

        null_cmds = [c for c in loaded_cmds if c and c[0] == "module-null-sink"]
        self.assertGreaterEqual(len(null_cmds), 2)
        joined = " ".join(null_cmds[0])
        # Must use double quotes (pipewire-pulse splits single quotes on whitespace -> truncated "Vice:")
        self.assertIn('device.description="Vice - Game Audio"', joined)
        self.assertNotIn("'Vice:", joined)
        self.assertIn("priority.session=0", joined)

    def test_wayland_game_capture_kdotool_geometry_monitor_and_portal_args(self) -> None:
        raw_geo = "Window {1234-abcd}\n  Position: 320,180.4\n  Geometry: 1280x720\n"
        self.assertEqual(active_window.parse_kdotool_geometry(raw_geo), (320, 180, 1280, 720))

        monitors = [
            {"name": "DP-1", "x": 0, "y": 0, "w": 2048, "h": 1152, "width": 2560, "height": 1440, "scale": 1.25},
            {"name": "HDMI-A-1", "x": 2048, "y": 0, "w": 1920, "h": 1080, "width": 1920, "height": 1080, "scale": 1.0},
        ]
        # Fullscreen game on DP-1 -> native monitor capture (-w DP-1)
        mon, _ = active_window.resolve_wayland_capture_target((0, 0, 2048, 1152), monitors=monitors)
        self.assertEqual(mon, "DP-1")

        # Windowed game on 1.25x scaled DP-1 -> physical pixel region (-w region)
        mon2, phys = active_window.resolve_wayland_capture_target((200, 100, 1280, 720), monitors=monitors)
        self.assertIsNone(mon2)
        self.assertEqual(phys, (250, 125, 1600, 900))

        # GSR args for Portal, Monitor pin, and Region pin
        rc = RecordingConfig(window_capture=True, wayland_game_capture_mode="portal")
        portal_args = recorder._gsr_capture_args(rc, [], portal_capture=True)
        self.assertEqual(portal_args[:4], ["-w", "portal", "-restore-portal-session", "yes"])
        self.assertIn("-portal-session-token-filepath", portal_args)

        mon_args = recorder._gsr_capture_args(rc, [], game_monitor_override="DP-1")
        self.assertEqual(mon_args, ["-w", "DP-1"])

        reg_args = recorder._gsr_capture_args(rc, [], region_override=(250, 125, 1600, 900))
        self.assertEqual(reg_args, ["-w", "1600x900+250+125"])

        # Wayland support detection
        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "wayland"}, clear=True):
            self.assertFalse(recorder.gsr_window_capture_supported())
            self.assertTrue(recorder.gsr_wayland_game_capture_supported("portal"))
            with mock.patch("vice.active_window.supports_wayland_window_rect", return_value=True):
                self.assertTrue(recorder.gsr_wayland_game_capture_supported("region"))

    def test_daemon_wayland_game_capture_loop_pins_region_and_portal(self) -> None:
        from vice import main as main_mod

        class _StubRec:
            name = "gpu-screen-recorder"
            window_override = None
            region_override = None
            game_monitor_override = None
            portal_capture = False
            display_override = None
            stopped = 0

            def is_healthy(self) -> bool:
                return True

            def on_clip_saved(self, _cb) -> None:
                pass

            async def stop(self) -> None:
                self.stopped += 1

        cfg = Config(recording=RecordingConfig(window_capture=True, wayland_game_capture_mode="region"))
        stub = _StubRec()
        with mock.patch("vice.main.load_config", return_value=cfg), \
             mock.patch("vice.main.create_recorder", return_value=stub), \
             mock.patch("vice.main.HotkeyListener"), \
             mock.patch("vice.main.can_access_hotkeys", return_value=True):
            daemon = main_mod.ViceDaemon()

        restarts: list[tuple] = []

        async def _fake_restart():
            restarts.append((daemon._window_capture_id, daemon._window_capture_monitor, daemon._window_capture_region, daemon._portal_capture_active))
            return True

        daemon._restart_recorder_for_config = _fake_restart  # type: ignore[method-assign]
        daemon._match_game = lambda win: "Counter-Strike 2" if win and win.get("class") == "cs2" else None  # type: ignore[method-assign]

        ticks = 0

        async def _stop_after_one(_s):
            nonlocal ticks
            ticks += 1
            if ticks >= 1:
                raise asyncio.CancelledError()

        async def _run_region():
            with mock.patch("vice.main.gsr_window_capture_supported", return_value=False), \
                 mock.patch("vice.active_window.get_active_window", return_value={"process": "cs2", "class": "cs2", "pid": 42, "window_id": "{game-uuid}"}), \
                 mock.patch("vice.active_window.get_window_rect", return_value=(200, 100, 1280, 720)), \
                 mock.patch("vice.active_window.resolve_wayland_capture_target", return_value=(None, (200, 100, 1280, 720))), \
                 mock.patch("asyncio.sleep", side_effect=_stop_after_one):
                await daemon._window_capture_loop()

        asyncio.run(_run_region())
        self.assertEqual(restarts, [("{game-uuid}", None, (200, 100, 1280, 720), False)])

        # Portal mode activates portal capture once
        daemon.cfg.recording.wayland_game_capture_mode = "portal"
        daemon._portal_capture_active = False
        restarts.clear()

        async def _stop_now(_s):
            raise asyncio.CancelledError()

        async def _run_portal():
            with mock.patch("vice.main.gsr_window_capture_supported", return_value=False), \
                 mock.patch("asyncio.sleep", side_effect=_stop_now):
                await daemon._window_capture_loop()

        asyncio.run(_run_portal())
        self.assertEqual(restarts, [(None, None, None, True)])

    def test_open_window_list_parsing_and_manual_capture_target_pin(self) -> None:
        from vice import main as main_mod

        raw = json.dumps([
            {
                "window_id": "{cs2-uuid}",
                "title": "Counter-Strike 2",
                "class": "cs2",
                "pid": 1234,
                "x": 0, "y": 0, "w": 2560, "h": 1440,
                "minimized": False, "fullscreen": True, "active": False,
            },
            {
                "window_id": "{ff-uuid}",
                "title": "Mozilla Firefox",
                "class": "firefox",
                "pid": 5678,
                "x": 100, "y": 80, "w": 1280, "h": 720,
                "minimized": False, "fullscreen": False, "active": True,
            },
        ])
        parsed = active_window.parse_kdotool_window_list(raw)
        self.assertEqual([w["window_id"] for w in parsed], ["{cs2-uuid}", "{ff-uuid}"])
        self.assertTrue(parsed[0]["fullscreen"])

        # Manual target locking on Wayland (even with window_capture=False!)
        class _FakeGSR(recorder.GSRRecorder):
            def __init__(self, cfg: Config) -> None:
                super().__init__(cfg)
                self.restarts = 0

            async def start(self) -> None:
                self.restarts += 1

            async def stop(self) -> None:
                pass

        cfg = Config(recording=RecordingConfig(window_capture=False))
        fake_rec = _FakeGSR(cfg)
        with mock.patch("vice.main.load_config", return_value=cfg), \
             mock.patch("vice.main.create_recorder", return_value=fake_rec), \
             mock.patch("vice.main.HotkeyListener"), \
             mock.patch("vice.main.can_access_hotkeys", return_value=True):
            daemon = main_mod.ViceDaemon()

        applied: list[tuple] = []

        async def _fake_restart() -> bool:
            applied.append((
                daemon._window_capture_id,
                daemon._window_capture_monitor,
                daemon._window_capture_region,
                daemon._portal_capture_active,
                daemon._manual_target,
            ))
            return True

        daemon._restart_recorder_for_config = _fake_restart  # type: ignore[method-assign]

        async def _go():
            with mock.patch("vice.main.gsr_window_capture_supported", return_value=False), \
                 mock.patch("vice.active_window.get_window_rect", return_value=(100, 80, 1280, 720)), \
                 mock.patch("vice.active_window.resolve_wayland_capture_target", return_value=(None, (100, 80, 1280, 720))):
                res = await daemon._set_manual_capture_target({
                    "mode": "window",
                    "window_id": "{ff-uuid}",
                    "title": "Mozilla Firefox",
                    "class": "firefox",
                })
                self.assertTrue(res["ok"])
                self.assertEqual(res["capture_target"]["title"], "Mozilla Firefox")
                # Even with window_capture=False, _gsr_capture_args honors region_override
                args = recorder._gsr_capture_args(
                    cfg.recording, [],
                    region_override=daemon._window_capture_region,
                )
                self.assertEqual(args, ["-w", "1280x720+100+80"])

                # Portal lock stops auto-region loop so it can never be hijacked!
                res_portal = await daemon._set_manual_capture_target({"mode": "portal", "reset_token": False})
                self.assertTrue(res_portal["ok"])
                self.assertTrue(daemon._portal_capture_active)
                self.assertIsNone(daemon._window_capture_task)

                # Reset back to Auto clears the lock
                res2 = await daemon._set_manual_capture_target({"mode": "auto"})
                self.assertTrue(res2["ok"])
                self.assertIsNone(res2["capture_target"])
                if daemon._window_capture_task:
                    daemon._window_capture_task.cancel()

        asyncio.run(_go())
        self.assertEqual(len(applied), 3)
        self.assertEqual(applied[0][0], "{ff-uuid}")
        self.assertEqual(applied[0][2], (100, 80, 1280, 720))
        self.assertTrue(applied[1][3])

    def test_gsr_portal_try_start_handshake_and_cancel(self) -> None:
        from vice.config import Config, OutputConfig, RecordingConfig
        from vice.recorder import GSRRecorder, GSR_PORTAL_CANCELED_ERROR

        class _FakeStream:
            def __init__(self, lines: list[bytes]) -> None:
                self._lines = list(lines)

            async def readline(self) -> bytes:
                if self._lines:
                    await asyncio.sleep(0.01)
                    return self._lines.pop(0)
                return b""

            async def read(self) -> bytes:
                return b""

        class _FakeProc:
            def __init__(self, lines: list[bytes], rc: int | None) -> None:
                self.pid = 999999
                self.stderr = _FakeStream(lines)
                self.returncode = rc
                self._rc_after = rc

            async def wait(self) -> int:
                if self._rc_after is None:
                    await asyncio.sleep(5)
                    return 0
                return self._rc_after

        with tempfile.TemporaryDirectory() as td:
            cfg = Config(
                recording=RecordingConfig(window_capture=True, wayland_game_capture_mode="portal"),
                output=OutputConfig(directory=td),
            )
            rec = GSRRecorder(cfg)
            rec.portal_capture = True

            # 1. Successful portal selection negotiates size & returns None
            ok_proc = _FakeProc([
                b"gsr info: gsr_capture_portal_start: waiting for pipewire negotiation\n",
                b"gsr info: pipewire:    Size: 2560x1375\n",
                b"gsr info: gsr_capture_portal_start: pipewire negotiation finished\n",
            ], rc=None)

            async def _run_ok():
                with mock.patch("vice.recorder._spawn_capture", new=mock.AsyncMock(return_value=ok_proc)), \
                     mock.patch("vice.recorder._signal_group"), \
                     mock.patch("vice.recorder._unregister_capture"):
                    return await rec._try_start(cpu_encoder=False)

            self.assertIsNone(asyncio.run(_run_ok()))
            self.assertEqual(rec.portal_negotiated_size, "2560x1375")

            # 2. User cancels KDE portal dialog -> returns error detail cleanly
            cancel_proc = _FakeProc([
                b"gsr error: gsr_capture_portal_setup: desktop portal capture failed. It seems like desktop portal capture was canceled by the user.\n",
            ], rc=1)

            async def _run_cancel():
                with mock.patch("vice.recorder._spawn_capture", new=mock.AsyncMock(return_value=cancel_proc)), \
                     mock.patch("vice.recorder._signal_group"), \
                     mock.patch("vice.recorder._unregister_capture"):
                    return await rec._try_start(cpu_encoder=False)

            err = asyncio.run(_run_cancel())
            self.assertIsNotNone(err)
            self.assertIn(GSR_PORTAL_CANCELED_ERROR, (err or "").lower())

    def test_catbox_upload_caching_and_game_folder_organization(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer
        from vice import active_window
        from vice.config import Config, OutputConfig, SharingConfig
        from vice.share import ShareServer

        # 1. Proton / Wine .exe + window title + STEAM_COMPAT_DATA_PATH detection
        env_bytes = b"HOME=/home/arda\0STEAM_COMPAT_DATA_PATH=/home/arda/.local/share/Steam/steamapps/compatdata/1144200\0"
        self.assertEqual(active_window._extract_steam_app_id_from_environ(env_bytes), "1144200")
        self.assertEqual(
            active_window.clean_game_window_title("Ready Or Not (64-bit, DX12)™"),
            "Ready Or Not",
        )
        self.assertIsNone(active_window.clean_game_window_title("Discord Phoenix"))
        with mock.patch(
            "vice.active_window.read_host_proc",
            return_value=b"Z:\\games\\Bodycam\\Bodycam\\Binaries\\Win64\\Bodycam-Win64-Shipping.exe\0",
        ):
            self.assertEqual(active_window.read_wine_exe_name(4242), "Bodycam")

        # 2. Catbox upload endpoint, cache reuse, force re-upload, and game subfolder organization
        async def _run() -> None:
            from vice.playlists import PlaylistStore
            from vice.storage import ClipMetadataStore
            with tempfile.TemporaryDirectory() as td:
                out_dir = Path(td)
                clip = out_dir / "Vice_Clip_1_Ready-or-Not.mp4"
                clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
                cfg = Config(
                    output=OutputConfig(
                        directory=str(out_dir),
                        organize_by_game_folders=True,
                        auto_playlist_by_game=True,
                    ),
                    sharing=SharingConfig(
                        port=0,
                        share_provider="catbox",
                        cloudflare_tunnel=False,
                    ),
                )
                with mock.patch("vice.share.CLIP_GAMES_PATH", out_dir / "clip_games.json"), \
                     mock.patch("vice.share.SHARE_TOKENS_PATH", out_dir / "tokens.json"):
                    srv = ShareServer(cfg)
                    srv.clip_meta = ClipMetadataStore(out_dir / "clip_meta.json")
                    srv.playlists = PlaylistStore(out_dir / "playlists.json")
                    srv._clips["Vice_Clip_1_Ready-or-Not"] = clip
                    srv._clip_games["Vice_Clip_1_Ready-or-Not"] = "Ready or Not"

                    uploads: list[str] = []

                    async def _fake_upload(path: Path, *, userhash: str = "", api_url: str = "") -> str:
                        uploads.append(path.name)
                        return f"https://files.catbox.moe/clip{len(uploads)}.mp4"

                    srv.upload_to_catbox = _fake_upload  # type: ignore[method-assign]

                    async with TestClient(TestServer(srv._local_app)) as client:
                        # First call uploads to catbox.moe
                        r1 = await client.post("/api/clips/Vice_Clip_1_Ready-or-Not/catbox")
                        self.assertEqual(r1.status, 200)
                        d1 = await r1.json()
                        self.assertTrue(d1["ok"])
                        self.assertFalse(d1["cached"])
                        self.assertEqual(d1["share_url"], "https://files.catbox.moe/clip1.mp4")
                        self.assertEqual(srv.share_url("Vice_Clip_1_Ready-or-Not"), "https://files.catbox.moe/clip1.mp4")

                        # Second call reuses cache without re-uploading
                        r2 = await client.post("/api/clips/Vice_Clip_1_Ready-or-Not/catbox")
                        d2 = await r2.json()
                        self.assertTrue(d2["cached"])
                        self.assertEqual(d2["share_url"], "https://files.catbox.moe/clip1.mp4")
                        self.assertEqual(len(uploads), 1)

                        # Force re-upload via /catbox rotates to a new catbox URL
                        r3 = await client.post("/api/clips/Vice_Clip_1_Ready-or-Not/catbox", json={"force": True})
                        d3 = await r3.json()
                        self.assertEqual(d3["share_url"], "https://files.catbox.moe/clip2.mp4")
                        self.assertEqual(len(uploads), 2)

                        # Organize existing clips moves into per-game subfolder & builds auto-playlist
                        r4 = await client.post("/api/clips/organize", json={"folders": True})
                        self.assertEqual(r4.status, 200)
                        d4 = await r4.json()
                        self.assertEqual(d4["moved"], 1)
                        self.assertEqual(d4["categorized"], 1)
                        expected_path = out_dir / "Ready or Not" / "Vice_Clip_1_Ready-or-Not.mp4"
                        self.assertTrue(expected_path.exists())
                        self.assertEqual(srv._clips["Vice_Clip_1_Ready-or-Not"], expected_path)

        asyncio.run(_run())

    def test_ascii_upload_filename_mullvad_exclude_and_github_commit_updater(self) -> None:
        from vice import updates
        from vice.config import Config
        from vice.share import ShareServer

        # Non-ASCII filename sanitization for PHP multipart endpoints
        self.assertEqual(
            ShareServer._ascii_upload_filename(Path("Sayori-görünce-mix.mp4")),
            "Sayori-gorunce-mix.mp4",
        )
        self.assertEqual(
            ShareServer._ascii_upload_filename(Path("Vice_Clip_17.mkv"), ext_override=".mp4"),
            "Vice_Clip_17.mp4",
        )

        # GitHub auto-updater points at cloaker78/Vice-Xtra and detects new commits on main
        self.assertIn("cloaker78/Vice-Xtra", updates.RELEASES_URL)
        self.assertIn("cloaker78/Vice-Xtra", updates.COMMITS_URL)
        cache = {
            "kind": "commit",
            "commit": "abcdef1234567890abcdef1234567890abcdef12",
            "version": "2.10.0+abcdef1",
            "url": "https://github.com/cloaker78/Vice-Xtra/commit/abcdef1",
            "notes": ["Add catbox.moe upload"],
        }
        self.assertIsNone(updates.available(cache, installed_commit="abcdef1234567890abcdef1234567890abcdef12"))
        found = updates.available(cache, installed_commit="1111111111111111111111111111111111111111")
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["version"], "2.10.0+abcdef1")
        self.assertTrue(found["can_auto_install"])

        # mullvad-exclude path sends upload over real network and parses HTTP 200 URL
        async def _run_mullvad() -> str:
            with tempfile.TemporaryDirectory() as td:
                clip = Path(td) / "Sayori-görünce-mix.mp4"
                clip.write_bytes(b"\x00" * 128)
                srv = ShareServer(Config())

                class _Proc:
                    returncode = 0
                    async def communicate(self):
                        return (b"https://files.catbox.moe/abc123.mp4\n200", b"")

                captured_cmd: list[str] = []

                async def _fake_exec(*cmd, **kwargs):
                    captured_cmd.extend(str(c) for c in cmd)
                    return _Proc()

                with mock.patch("vice.share.shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("mullvad-exclude", "curl") else None), \
                     mock.patch("vice.share.asyncio.create_subprocess_exec", side_effect=_fake_exec):
                    url = await srv.upload_to_catbox(clip)
                self.assertEqual(captured_cmd[0], "/usr/bin/mullvad-exclude")
                self.assertIn("filename=Sayori-gorunce-mix.mp4", " ".join(captured_cmd))
                return url

        self.assertEqual(asyncio.run(_run_mullvad()), "https://files.catbox.moe/abc123.mp4")


if __name__ == "__main__":
    unittest.main()
