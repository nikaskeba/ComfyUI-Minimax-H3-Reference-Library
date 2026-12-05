"""In-memory dense video contact sheets and source audio."""
import hashlib
import math
from pathlib import Path

import av
import numpy as np
import torch
from PIL import Image, ImageDraw, ImageOps
import folder_paths
import comfy.model_management as model_management
from comfy_extras.nodes_audio import load as load_audio

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
SHEET_RATIOS = {"16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1.0, "9:16": 9 / 16, "Source": None}


def _video_files():
    root = Path(folder_paths.get_input_directory())
    found = []
    if root.is_dir():
        for path in root.rglob("*"):
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
                found.append(path.relative_to(root).as_posix())
    return sorted(found, key=str.lower) or ["No videos found in ComfyUI/input"]


def _resolve_input_video(selection):
    input_root = Path(folder_paths.get_input_directory()).resolve()
    video = (input_root / selection).resolve()
    try:
        video.relative_to(input_root)
    except ValueError as exc:
        raise ValueError("Selected video must be inside ComfyUI/input") from exc
    if not video.is_file() or video.suffix.lower() not in VIDEO_EXTENSIONS:
        raise FileNotFoundError(f"Video not found: {video}")
    return video



def dense_sheets(path, start, duration, fps, max_side, show_timestamps=True,
                 show_borders=True, sheet_ratio="16:9"):
    sheets=[]
    tiles=[]
    frames=[]
    next_time=start
    finish=start+duration if duration>0 else math.inf
    with av.open(str(path)) as container:
        stream=next(iter(container.streams.video),None)
        if stream is None:
            raise ValueError("Selected file has no video stream.")
        origin=float(stream.start_time or 0)*float(stream.time_base)
        if start:
            container.seek(int((start+origin)/float(stream.time_base)),stream=stream,backward=True)
        for frame in container.decode(stream):
            model_management.throw_exception_if_processing_interrupted()
            if frame.time is None:
                continue
            timestamp=float(frame.time)-origin
            if timestamp>=finish:
                break
            if timestamp+1e-6<next_time:
                continue
            image=frame.to_image().convert("RGB")
            if max_side:
                image.thumbnail((max_side,max_side),Image.Resampling.LANCZOS)
            # Fixed tile size keeps sheet batches uniform, including the last page.
            if not sheets and not tiles:
                tile_size=image.size
            frame_image=ImageOps.fit(image,tile_size,method=Image.Resampling.LANCZOS)
            frames.append(torch.from_numpy(np.asarray(frame_image,dtype=np.float32)/255.0))
            tiles.append((image, f"{max(0.0,next_time-start):.2f}s"))
            next_time=start+(math.floor((timestamp-start)*fps+1e-6)+1)/fps
            if len(tiles)==16:
                sheets.append(make_sheet(tiles,tile_size,show_borders,show_timestamps,sheet_ratio));tiles=[]
        if tiles:
            sheets.append(make_sheet(tiles,tile_size,show_borders,show_timestamps,sheet_ratio))
    if not sheets:
        raise ValueError("No frames in the selected dense interval. Check dense start and duration.")
    return torch.stack(sheets),torch.stack(frames)


def _grid_shape(count, source_ratio, target_ratio):
    layouts=[]
    for rows in range(1,5):
        for columns in range(1,5):
            cells=rows*columns
            if cells<count:
                continue
            cell_ratio=target_ratio*rows/columns
            crop_cost=abs(math.log(cell_ratio/source_ratio))
            # Keep cells similar to source frames while limiting unused cells.
            score=crop_cost+(cells-count)/count
            layouts.append((round(score,9),cells-count,rows,columns))
    _,_,rows,columns=min(layouts)
    return rows,columns


def make_sheet(tiles,size,show_borders=True,show_timestamps=True,sheet_ratio="16:9"):
    if sheet_ratio not in SHEET_RATIOS:
        raise ValueError(f"Unknown contact-sheet ratio: {sheet_ratio}")
    source_ratio=size[0]/size[1]
    target_ratio=SHEET_RATIOS[sheet_ratio] or source_ratio
    width=4*max(size)
    height=round(width/target_ratio)
    gap=4 if show_borders else 0
    canvas=Image.new("RGB",(width,height),(255,230,0) if show_borders else "black")
    rows,columns=_grid_shape(len(tiles),source_ratio,target_ratio)
    for row in range(rows):
        top=round(row*height/rows)
        bottom=round((row+1)*height/rows)
        for column in range(columns):
            left=round(column*width/columns)
            right=round((column+1)*width/columns)
            box=(left+(gap if column==0 else gap//2),
                 top+(gap if row==0 else gap//2),
                 right-(gap if column==columns-1 else gap-gap//2),
                 bottom-(gap if row==rows-1 else gap-gap//2))
            index=row*columns+column
            if index<len(tiles):
                image,label=tiles[index]
                tile=ImageOps.fit(image,(box[2]-box[0],box[3]-box[1]),method=Image.Resampling.LANCZOS)
                if show_timestamps:
                    draw=ImageDraw.Draw(tile)
                    bounds=draw.textbbox((6,6),label)
                    draw.rectangle((3,3,bounds[2]+3,bounds[3]+3),fill="black")
                    draw.text((6,6),label,fill="white")
            else:
                tile=Image.new("RGB",(box[2]-box[0],box[3]-box[1]),"black")
            canvas.paste(tile,box[:2])
    return torch.from_numpy(np.asarray(canvas,dtype=np.float32)/255.0)


class H3VideoForensicAnalyzer:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required":{
            "video":(_video_files(),{"video_upload":True}),
            "dense_start_seconds":("FLOAT",{"default":0.0,"min":0.0,"step":0.1}),
            "dense_duration_seconds":("FLOAT",{"default":0.0,"min":0.0,"step":0.1,"tooltip":"0 samples through the end of the video."}),
            "dense_fps":("FLOAT",{"default":2.0,"min":0.1,"max":240.0,"step":0.1}),
            "preview_frame_max_side":("INT",{"default":320,"min":32,"max":4096,"step":32}),
            "show_timestamps":("BOOLEAN",{"default":True,"tooltip":"Show the sampled time on each contact-sheet frame."}),
            "show_borders":("BOOLEAN",{"default":True,"tooltip":"Show yellow spacing between contact-sheet frames."}),
            "sheet_ratio":(list(SHEET_RATIOS),{"default":"16:9","tooltip":"Fit every contact-sheet page to this aspect ratio. Source follows the source video's ratio."}),
        }}

    RETURN_TYPES=("IMAGE","AUDIO","IMAGE")
    RETURN_NAMES=("dense_contact_sheet","audio_out","sampled_frames")
    FUNCTION="analyze"
    CATEGORY="Skeba AI Nodes - Video/Forensics"
    DESCRIPTION="Adaptive contact sheets and source audio from the selected interval. Frame labels start at 0 seconds. No files are saved."

    @classmethod
    def IS_CHANGED(cls,video,**kwargs):
        path=_resolve_input_video(video)
        stat=path.stat()
        return hashlib.sha256(f"{path}:{stat.st_size}:{stat.st_mtime_ns}".encode()).hexdigest()

    def analyze(self,video,dense_start_seconds=0.0,dense_duration_seconds=0.0,dense_fps=2.0,preview_frame_max_side=320,show_timestamps=True,show_borders=True,sheet_ratio="16:9"):
        path=_resolve_input_video(video)
        start,duration,fps=map(float,(dense_start_seconds,dense_duration_seconds,dense_fps))
        if not all(math.isfinite(v) for v in (start,duration,fps)) or min(start,duration)<0 or fps<=0:
            raise ValueError("Dense start/duration must be nonnegative and FPS must be positive.")
        sheets,frames=dense_sheets(path,start,duration,fps,int(preview_frame_max_side),show_timestamps,show_borders,sheet_ratio)
        with av.open(str(path)) as container:
            has_audio=bool(container.streams.audio)
            length=float(container.duration or 0)/av.time_base
        end=start+duration if duration>0 else length
        if has_audio:
            waveform,sample_rate=load_audio(str(path))
            first=round(start*sample_rate)
            last=round(end*sample_rate) if duration>0 else waveform.shape[-1]
            segment=waveform[:,first:last]
            if segment.shape[-1]==0:
                segment=waveform.new_zeros((waveform.shape[0],1))
            audio={"waveform":segment.unsqueeze(0),"sample_rate":sample_rate}
        else:
            audio={"waveform":torch.zeros((1,1,max(1,round(max(0.0,end-start)*44100)))),"sample_rate":44100}
        return sheets,audio,frames


NODE_CLASS_MAPPINGS={"H3VideoForensicAnalyzer":H3VideoForensicAnalyzer}
NODE_DISPLAY_NAME_MAPPINGS={"H3VideoForensicAnalyzer":"H3 Video Forensic Analyzer"}
