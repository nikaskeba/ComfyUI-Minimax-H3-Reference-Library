"""Small CPU/FFmpeg integration tests, without loading models or the extension server."""

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import types
import wave
import numpy as np
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent.parent))
package=types.ModuleType("disk_test_package");package.__path__=[str(ROOT)];sys.modules[package.__name__]=package
spec = importlib.util.spec_from_file_location("disk_test_package.disk_video", ROOT / "disk_video.py")
disk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(disk)

import av
import torch
from comfy_api.latest import InputImpl, Types


def video(frames=24, width=64, height=48, fps=24, audio=True):
    images = torch.zeros(frames, height, width, 3)
    images[-6:, ..., 0] = 1
    waveform = torch.sin(torch.arange(round(frames / fps * 44100)) * (440 * 2 * torch.pi / 44100)) * .1
    return InputImpl.VideoFromComponents(Types.VideoComponents(
        images=images, frame_rate=fps,
        audio={"waveform": waveform[None, None], "sample_rate": 44100} if audio else None))


def inspect(path):
    with av.open(str(path)) as container:
        count = sum(1 for _ in container.decode(video=0))
    with av.open(str(path)) as container:
        audio = container.streams.audio[0]
        samples = sum(frame.samples for frame in container.decode(audio=0))
        return count, samples / audio.rate


class DiskVideoTests(unittest.TestCase):
    def setUp(self):
        self.user=tempfile.TemporaryDirectory()
        self.addCleanup(self.user.cleanup)
        patcher=patch.object(disk.folder_paths,"get_user_directory",return_value=self.user.name)
        patcher.start();self.addCleanup(patcher.stop)

    def test_export_seam_smoothing_preserves_length_and_sources(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(disk.folder_paths, "get_output_directory", return_value=directory):
            first = disk.SaveClipToFile().save(video())["result"][0]
            second = disk.SaveClipToFile().save(video(), accumulation={'accum':[first]})["result"][0]
            paths = [Path(c.get_stream_source()) for c in (first, second)]
            originals = [p.read_bytes() for p in paths]
            def joined(name, ms):
                path = Path(directory) / name
                disk._join_audio(paths, path, ms)
                with wave.open(str(path), 'rb') as audio:
                    return np.frombuffer(audio.readframes(audio.getnframes()), dtype='<i2').reshape(-1, 2)
            plain, smooth = joined('plain.wav', 0), joined('smooth.wav', 10)
            self.assertEqual(smooth.shape, (96000, 2))
            self.assertTrue(np.array_equal(smooth[:47760], plain[:47760]))
            self.assertTrue(np.array_equal(smooth[48240:], plain[48240:]))
            self.assertTrue(np.all(smooth[47999:48001] == 0))
            combined, _ = disk.combine_disk_clips([first, second], audio_seam_ms=10)
            frames, seconds = inspect(combined.get_stream_source())
            self.assertEqual(frames, 48)
            self.assertLess(abs(seconds - 2), .025)
            self.assertEqual([p.read_bytes() for p in paths], originals)
            token = disk.register_playlist(paths[0].parent)
            ids = [{'clip_id':p.stem, 'in_frame':2, 'out_frame':22} for p in paths]
            name = disk.CompilePlaylist().compile(token, json.dumps(ids), audio_seam_ms=10)['result'][0]
            frames, seconds = inspect(paths[0].parent / name)
            self.assertEqual(frames, 40)
            self.assertLess(abs(seconds - 40 / 24), .025)

    def test_final_combine_uses_one_continuous_original_audio_span(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(disk.folder_paths, "get_output_directory", return_value=directory):
            first = disk.SaveClipToFile().save(video())["result"][0]
            second = disk.SaveClipToFile().save(video(), accumulation={"accum": [first]})["result"][0]
            source = Path(directory) / "original.wav"
            rate = 48000
            samples = np.arange(3 * rate)
            # Half a second of lead-in makes the 12-frame offset observable.
            signal = np.rint(np.sin(samples * 880 * 2 * np.pi / rate) * 12000).astype('<i2')
            signal[:rate // 2] = 0
            with wave.open(str(source), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(rate)
                output.writeframes(signal.tobytes())
            combined, _ = disk.combine_disk_clips(
                [first, second], original_audio_path=source, original_audio_start_frame=12)
            frames, seconds = inspect(combined.get_stream_source())
            self.assertEqual(frames, 48)
            self.assertLess(abs(seconds - 2), .025)
            with av.open(combined.get_stream_source()) as container:
                output = np.concatenate([frame.to_ndarray().reshape(-1) for frame in container.decode(audio=0)])
            # The original 880 Hz source continues across the former clip join.
            for center in (int(.05 * rate), int(.75 * rate), int(1.25 * rate)):
                window = output[center:center + 4096].astype(float)
                self.assertGreater(np.sqrt(np.mean(window ** 2)), .05)
            with wave.open(str(source), "wb") as short:
                short.setnchannels(1)
                short.setsampwidth(2)
                short.setframerate(rate)
                short.writeframes(signal[:rate].tobytes())
            padded, _ = disk.combine_disk_clips(
                [first, second], original_audio_path=source, original_audio_start_frame=12)
            with av.open(padded.get_stream_source()) as container:
                tail = np.concatenate([frame.to_ndarray().reshape(-1) for frame in container.decode(audio=0)])
            self.assertLess(np.sqrt(np.mean(tail[int(1.5 * rate):int(1.6 * rate)].astype(float) ** 2)), .01)

    def test_destination_and_random_noise_seed(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(disk.folder_paths, "get_output_directory", return_value=directory):
            saver = disk.SaveClipToFile()
            first = saver.save(video(), output_folder="episodes", project_name="Test Show", noise=types.SimpleNamespace(seed=0), seed=123)
            folder, manifest = disk.playlist_manifest(first['ui']['skeba_playlist'][0])
            self.assertEqual(folder.parent, Path(directory) / 'episodes' / 'Test Show')
            self.assertEqual(manifest['clips'][0]['seed'], 0)
            second = saver.save(video(), accumulation={'accum': [first['result'][0]]}, output_folder='different', project_name='Other', noise=types.SimpleNamespace(seed=456))
            self.assertEqual(second['ui']['skeba_playlist'], first['ui']['skeba_playlist'])
            self.assertEqual(disk.playlist_manifest(first['ui']['skeba_playlist'][0])[1]['clips'][1]['seed'], 456)
            legacy = saver.save(video(), output_folder=True, project_name=True, seed=12)
            folder, manifest = disk.playlist_manifest(legacy['ui']['skeba_playlist'][0])
            self.assertEqual(folder.parent, Path(directory) / 'skeba_clips')
            self.assertEqual(manifest['clips'][0]['seed'], 12)
            with self.assertRaisesRegex(ValueError, 'RandomNoise'):
                saver.save(video(), noise=object())

    def test_live_playlist_registration_and_media_access(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(disk.folder_paths, "get_output_directory", return_value=directory), \
                patch.object(disk.folder_paths, "get_user_directory", return_value=str(Path(directory) / "user")):
            saver = disk.SaveClipToFile()
            first = saver.save(video(), prompt="First prompt")
            token = first["ui"]["skeba_playlist"][0]
            clip = first["result"][0]
            second = saver.save(video(), accumulation={"accum": [clip]}, prompt="Second prompt")
            self.assertEqual(second["ui"]["skeba_playlist"], [token])
            root, manifest = disk.playlist_manifest(token)
            self.assertEqual(len(manifest["clips"]), 2)
            self.assertEqual(manifest["clips"][1]["prompt"], "Second prompt")
            self.assertEqual(disk.playlist_media(token, manifest["clips"][0]["clip_id"]), Path(clip.get_stream_source()).resolve())
            self.assertIn(token, disk.playlist_projects())
            with self.assertRaises(FileNotFoundError):
                disk.playlist_media(token, "../../secret")
            with self.assertRaises(FileNotFoundError):
                disk.playlist_manifest("unknown")
            manifest["clips"][0]["filename"] = "../outside.mp4"
            (root / "manifest.json").write_text(json.dumps(manifest))
            with self.assertRaises(ValueError):
                disk.playlist_media(token, manifest["clips"][0]["clip_id"])

    def test_project_index_retries_windows_rename_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory).resolve()
            original_replace = disk.os.replace
            attempts = []

            def temporarily_locked(source, destination):
                attempts.append(Path(source))
                if len(attempts) == 1:
                    raise PermissionError(5, "Access is denied", str(destination))
                return original_replace(source, destination)

            with patch.object(disk.os, "replace", side_effect=temporarily_locked), \
                    patch.object(disk.time, "sleep"):
                token = disk.register_playlist(target)
            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[0], attempts[1])
            self.assertEqual(disk.playlist_projects()[token], str(target))
            self.assertFalse(list(Path(self.user.name).glob(".*.tmp")))

    def test_parallel_project_registration_preserves_all_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory, str(index)) for index in range(12)]
            tokens = []
            errors = []

            def register(path):
                try:
                    tokens.append(disk.register_playlist(path))
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=register, args=(path,)) for path in paths]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertFalse(errors)
            self.assertEqual(len(set(tokens)), len(paths))
            self.assertEqual(set(disk.playlist_projects().values()),
                             {str(path.resolve()) for path in paths})

    def test_manual_compile_and_finish(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(disk.folder_paths,"get_output_directory",return_value=directory):
            saved=disk.SaveClipToFile().save(video(),prompt="First")
            clip=saved["result"][0];token=saved["ui"]["skeba_playlist"][0]
            disk.FinishPlaylist().finish({"accum":[clip]})
            self.assertFalse(list(Path(clip.get_stream_source()).parent.glob("combined_*.mp4")))
            _,manifest=disk.playlist_manifest(token)
            result=disk.CompilePlaylist().compile(token,json.dumps([manifest["clips"][0]["clip_id"]]))
            path=disk.playlist_final(token,result["result"][0])
            self.assertTrue(path.is_file())
            self.assertEqual(inspect(path)[0],24)
            with self.assertRaises(FileNotFoundError):disk.playlist_final(token,"../bad.mp4")

    def test_prompt_manifest_and_temporary_concat(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(disk.folder_paths, "get_output_directory", return_value=directory):
            saver = disk.SaveClipToFile()
            prompt = '[s=5]\n[Shot 1] A guest says "Hello!"\nSecond line.'
            first, = saver.save(video(frames=17), prompt=prompt)["result"]
            bundle = Path(first.get_stream_source()).parent
            manifest = json.loads((bundle / "manifest.json").read_text())
            self.assertEqual(manifest["clips"][0]["prompt"], prompt)
            self.assertEqual(manifest["clips"][0]["frame_count"], 17)
            self.assertAlmostEqual(manifest["clips"][0]["duration_seconds"], 17 / 24)
            second, = saver.save(video(), accumulation={"accum": [first]})["result"]
            combined, _ = disk.combine_disk_clips([first, second], starting_video=video())
            manifest = json.loads((bundle / "manifest.json").read_text())
            self.assertEqual(len(manifest["clips"]), 2)
            self.assertEqual(manifest["clips"][1]["prompt"], "")
            self.assertEqual(Path(manifest["clips"][1]["previous_file"]), Path(first.get_stream_source()).resolve())
            final = manifest["combined_videos"][0]
            self.assertEqual(final["filename"], Path(combined.get_stream_source()).name)
            self.assertEqual([c["role"] for c in final["clips"]], ["starting", "generated", "generated"])
            self.assertFalse(list(bundle.glob("concat*.txt")))

    def test_preview_returns_ui_and_preserves_disk_clip(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(disk.folder_paths, "get_output_directory", return_value=directory), \
                patch.object(disk.folder_paths, "get_temp_directory", return_value=str(Path(directory) / "temp")):
            result = disk.SaveClipToFile().save(video(), preview_clip=True)
            self.assertIsInstance(result["result"][0], disk.DiskClip)
            self.assertTrue(result["result"][0].get_stream_source().endswith(".mp4"))
            descriptor = result["ui"]["skeba_clip_preview"][0]
            preview = Path(directory) / "temp" / descriptor["subfolder"] / descriptor["filename"]
            self.assertEqual(descriptor["type"], "temp")
            frames, seconds = inspect(preview)
            self.assertEqual(frames, 24)
            self.assertLess(abs(seconds - 1), .025)

    def test_project_bundle_paths(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(disk.folder_paths, "get_output_directory", return_value=directory):
            saver = disk.SaveClipToFile()
            first, = saver.save(video(), output_folder="Videos", project_name="Episode's test")["result"]
            bundle = Path(first.get_stream_source()).parent
            self.assertEqual(bundle.parent, Path(directory) / "Videos" / "Episode's test")
            second, = saver.save(video(), accumulation={"accum": [first]}, output_folder="Videos", project_name="Episode's test")["result"]
            self.assertEqual(Path(second.get_stream_source()).parent, bundle)
            combined, _ = disk.combine_disk_clips([first, second])
            self.assertEqual(Path(combined.get_stream_source()).parent, bundle)
            self.assertEqual(inspect(combined.get_stream_source())[0], 48)
            other, = saver.save(video(), output_folder=str(Path(directory) / "absolute"), project_name="Project")["result"]
            self.assertEqual(Path(other.get_stream_source()).parent.parent, Path(directory) / "absolute" / "Project")
            with self.assertRaises(ValueError):
                saver.save(video(), project_name="../outside")

    def test_save_accumulate_combine_and_tail(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(disk.folder_paths, "get_output_directory", return_value=directory):
            saver = disk.SaveClipToFile()
            first, = saver.save(video())["result"]
            second, = saver.save(video(audio=False), accumulation={"accum": [first]})["result"]
            self.assertEqual(Path(first.get_stream_source()).parent, Path(second.get_stream_source()).parent)
            self.assertEqual(inspect(first.get_stream_source())[0], 24)
            self.assertLess(abs(inspect(first.get_stream_source())[1] - 1.0), .025)
            tail = first.seam_frames(6)
            self.assertEqual(tuple(tail.shape), (6, 48, 64, 3))
            self.assertGreater(tail[..., 0].mean(), .9)
            # Concatenation must never decode clips through get_components.
            with patch.object(disk.DiskClip, "get_components", side_effect=AssertionError("decoded during concat")):
                combined, count = disk.combine_disk_clips([first, second])
            self.assertEqual(count, 2)
            frames, seconds = inspect(combined.get_stream_source())
            self.assertEqual(frames, 48)
            self.assertLess(abs(seconds - 2), .025)  # final AAC packet padding

    def test_bookends_resize_fps_and_silence(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(disk.folder_paths, "get_output_directory", return_value=directory):
            clip, = disk.SaveClipToFile().save(video())["result"]
            result, count = disk.combine_disk_clips([clip], video(12, 96, 64, 12, False), video(30, 48, 64, 30))
            self.assertEqual(count, 3)
            self.assertEqual(disk._geometry(result.get_stream_source())[:2], (64, 48))
            frames, seconds = inspect(result.get_stream_source())
            self.assertEqual(frames, 72)
            self.assertLess(abs(seconds - 3), .025)

    def test_mismatched_clips_rejected(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(disk.folder_paths, "get_output_directory", return_value=directory):
            saver = disk.SaveClipToFile()
            first, = saver.save(video())["result"]
            second, = saver.save(video(width=96))["result"]
            with self.assertRaisesRegex(ValueError, "matching dimensions"):
                disk.combine_disk_clips([first, second])

    def test_fractional_durations_and_final_save(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(disk.folder_paths, "get_output_directory", return_value=directory):
            clips = []
            saver = disk.SaveClipToFile()
            for _ in range(6):
                clip, = saver.save(video(frames=17), accumulation={"accum": clips})["result"]
                clips.append(clip)
            result, _ = disk.combine_disk_clips(clips)
            destination = Path(directory) / "final.mp4"
            result.save_to(str(destination), format=Types.VideoContainer.MP4, codec=Types.VideoCodec.H264)
            frames, seconds = inspect(destination)
            self.assertEqual(frames, 102)
            self.assertLess(abs(seconds - 102 / 24), .025)


if __name__ == "__main__":
    unittest.main()
