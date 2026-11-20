"""Получение форматов YouTube и подготовка файлов для отправки."""
import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

import yt_dlp

LOG = logging.getLogger(__name__)
MEDIA_EXTENSIONS = {'.mp4', '.mkv', '.webm', '.m4a', '.mp3', '.opus', '.ogg', '.aac', '.ts', '.3gp', '.flv'}


def youtube_options() -> dict:
    runtimes = {name: {'path': executable}
                for name in ('deno', 'node') if (executable := shutil.which(name))}
    options = {
        'quiet': True,
        'noprogress': True,
        'noplaylist': True,
        'socket_timeout': 25,
        'extractor_retries': 2,
        'js_runtimes': runtimes,
    }
    cookiefile = os.getenv('YOUTUBE_COOKIEFILE', '/app/data/cookies.txt')
    if Path(cookiefile).is_file():
        options['cookiefile'] = cookiefile
    return options


def get_metadata(url: str, max_duration: int) -> dict:
    with yt_dlp.YoutubeDL(youtube_options()) as ydl:
        info = ydl.extract_info(url, download=False, process=False)
    if not info:
        raise ValueError('Не удалось получить информацию о видео.')
    if info.get('live_status') in ('is_live', 'is_upcoming', 'post_live') or info.get('is_live'):
        raise ValueError('Можно скачать видео после завершения и обработки трансляции.')
    if (info.get('duration') or 0) > max_duration:
        raise ValueError(f'Лимит длительности — {max_duration // 60} мин.')
    if not info.get('formats'):
        raise ValueError('YouTube не предоставил доступные форматы для этой ссылки.')
    return info


def estimate_bytes(fmt: dict, duration: float) -> float | None:
    size = fmt.get('filesize') or fmt.get('filesize_approx')
    if size:
        return size
    bitrate = fmt.get('tbr') or fmt.get('vbr') or fmt.get('abr')
    return duration * bitrate * 125 if duration and bitrate else None


def has_codec(fmt: dict, stream: str) -> bool:
    return fmt.get(stream) not in (None, 'none')


def short_edge(fmt: dict) -> int:
    width, height = fmt.get('width'), fmt.get('height')
    return min(width, height) if width and height else height or width or 0


def is_h264(codec: str | None) -> bool:
    return (codec or '').startswith(('avc1', 'avc3', 'h264'))


def is_aac(codec: str | None) -> bool:
    return (codec or '').startswith(('mp4a', 'aac'))


def select_video(context: dict, edge: int, duration: float, max_bytes: int):
    # yt-dlp передаёт форматы в порядке от худшего к лучшему.
    formats = list(reversed(context['formats']))
    videos = [fmt for fmt in formats if has_codec(fmt, 'vcodec')]
    audio = [fmt for fmt in formats if has_codec(fmt, 'acodec') and not has_codec(fmt, 'vcodec')]
    has_audio = bool(audio) or any(has_codec(fmt, 'acodec') for fmt in videos)
    candidates = []
    for index, video in enumerate(videos):
        if has_codec(video, 'acodec') or not has_audio:
            tracks = [(video,)]
        else:
            tracks = [(video, sound) for sound in audio]
        for streams in tracks:
            sound = streams[-1]
            sizes = [estimate_bytes(stream, duration) for stream in streams]
            size = sum(sizes) if all(sizes) else float('inf')
            compatible = is_h264(video.get('vcodec')) and (
                not has_audio or is_aac(sound.get('acodec')))
            resolution = short_edge(video)
            scale = resolution > edge
            rank = (not scale, min(resolution, edge), compatible,
                    -max(0, resolution - edge), -len(streams), -index)
            candidates.append((size, rank, streams))

    if not candidates:
        return
    budget = max_bytes * 0.97
    fitting = [candidate for candidate in candidates if candidate[0] <= budget]
    unknown = [candidate for candidate in candidates if candidate[0] == float('inf')]
    if fitting or (unknown and duration <= 180):
        _, _, streams = max(fitting + (unknown if duration <= 180 else []),
                            key=lambda candidate: candidate[1])
    else:
        def fallback_rank(candidate):
            size, rank, streams = candidate
            resolution = short_edge(streams[0])
            return (size != float('inf'), resolution <= edge,
                    min(resolution, 360), -size, rank)
        _, _, streams = max(candidates, key=fallback_rank)

    if len(streams) == 1:
        yield streams[0]
    else:
        yield {
            'format_id': '+'.join(fmt['format_id'] for fmt in streams),
            'ext': 'mkv',
            'requested_formats': list(streams),
            'protocol': '+'.join(fmt['protocol'] for fmt in streams),
        }


def run_media(command: list[str]) -> str:
    result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8',
                            errors='replace', check=False)
    if result.returncode:
        LOG.warning('%s: %s', command[0], result.stderr[-1500:].strip())
        raise RuntimeError('FFmpeg не смог обработать файл.')
    return result.stdout


def prepare_file(source: Path, kind: str, max_bytes: int) -> Path:
    probe = json.loads(run_media([
        'ffprobe', '-v', 'error', '-show_entries',
        'format=duration:stream=codec_type,codec_name,width,height', '-of', 'json', str(source),
    ]))
    duration = float(probe['format']['duration'])
    video = next((s for s in probe['streams'] if s['codec_type'] == 'video'), None)
    audio = next((s for s in probe['streams'] if s['codec_type'] == 'audio'), None)
    fits = source.stat().st_size <= max_bytes
    command = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', '-i', str(source)]
    if kind == 'mp3':
        if not audio:
            raise ValueError('В этом видео нет звуковой дорожки.')
        if source.suffix == '.mp3' and fits:
            return source
        output = source.with_name('ready.mp3')
        for margin in (0.94, 0.83):
            budget = int(max_bytes * 8 * margin / max(duration, 1) / 1000)
            bitrate = max((rate for rate in (16, 24, 32, 48, 64, 96, 112, 128, 160, 192)
                           if rate <= budget), default=0)
            if not bitrate:
                break
            audio_command = command + ['-map', '0:a:0', '-c:a', 'libmp3lame',
                                    '-b:a', f'{bitrate}k', str(output)]
            run_media(audio_command)
            if output.stat().st_size <= max_bytes:
                return output
    else:
        if not video:
            raise ValueError('В файле отсутствует видеодорожка.')
        edge = int(kind)
        scale = short_edge(video) > edge
        output = source.with_name('ready.mp4')
        compatible_video = is_h264(video['codec_name'])
        compatible_audio = not audio or is_aac(audio['codec_name'])
        compatible = compatible_video and compatible_audio
        if fits and not scale and compatible and source.suffix == '.mp4':
            return source

        command += ['-map', '0:v:0', '-map', '0:a:0?']
        mp4_options = ['-movflags', '+faststart', str(output)]
        if fits and not scale and compatible_video:
            audio_options = ['-c:a', 'copy'] if compatible_audio else ['-c:a', 'aac', '-b:a', '96k']
            run_media(command + ['-c:v', 'copy'] + audio_options + mp4_options)
            if output.stat().st_size <= max_bytes:
                return output

        for margin in (0.92, 0.79):
            budget = int(max_bytes * 8 * margin / max(duration, 1) / 1000)
            audio_rate = min(96, max(32, budget // 4)) if audio else 0
            video_rate = min(budget - audio_rate, 1400 if edge <= 360 else 4000)
            if video_rate < 48:
                break
            # На низком битрейте меньший кадр быстрее кодируется и лучше сохраняет детали.
            limit = min(edge, 240 if video_rate < 240 else 360 if video_rate < 550 else edge)
            dimension = 'iw' if video['width'] < video['height'] else 'ih'
            fixed = f'trunc(min({dimension}\\,{limit})/2)*2'
            dimensions = f'{fixed}:-2' if dimension == 'iw' else f'-2:{fixed}'
            run_media(command + [
                '-vf', f'scale={dimensions}', '-c:v', 'libx264', '-preset', 'veryfast',
                '-pix_fmt', 'yuv420p', '-threads', '2', '-b:v', f'{video_rate}k',
                '-maxrate', f'{video_rate}k', '-bufsize', f'{video_rate * 2}k',
                '-c:a', 'aac', '-b:a', f'{audio_rate or 32}k',
            ] + mp4_options)
            if output.stat().st_size <= max_bytes:
                return output
    raise ValueError(
        f'Видео не помещается в лимит {max_bytes // 1_000_000} МБ. '
        'Попробуй более короткое видео или MP3. Для длинных видео в хорошем качестве '
        'нужен Local Bot API на VPS.'
    )


def download_media(info: dict, kind: str, folder: Path, max_bytes: int,
                   progress_hook=None) -> Path:
    options = youtube_options() | {
        'outtmpl': str(folder / 'source.%(ext)s'),
        'concurrent_fragment_downloads': 4,
        'fragment_retries': 3,
        'retries': 3,
        'skip_unavailable_fragments': False,
    }
    if progress_hook:
        options['progress_hooks'] = [progress_hook]
    duration = info.get('duration') or 0
    if kind == 'mp3':
        options['format'] = 'bestaudio/best'
    else:
        options['format'] = lambda context: select_video(context, int(kind), duration, max_bytes)
        options['merge_output_format'] = 'mkv'
    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.process_ie_result(info, download=True)
    source = next((p for p in folder.glob('source.*') if p.suffix.lower() in MEDIA_EXTENSIONS), None)
    if source is None:
        raise RuntimeError('yt-dlp не создал файл.')
    return prepare_file(source, kind, max_bytes)
