#!/usr/bin/env python3
"""Composite v5 in presentation order with Pillow/libraqm, then master the stereo mix.

Use a Python environment with Pillow (RAQM) and NumPy, plus FFmpeg on PATH.
The Blender builder supplies segment videos, camera tracks and physical event times.
"""
import argparse
from bisect import bisect_right
from functools import lru_cache
import json
import math
from pathlib import Path
import subprocess
import wave

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, features

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
from paths import Layout, add_aspect_argument, require_isolated

LAYOUT = Layout(ROOT)
WORK = LAYOUT.build
GOLD = "#FFD54F"
ANTIQUE_GOLD = "#D4AF37"
# Editorial breaks follow the Hindi syntax. The aligned recording supplies all times.
PHRASES = {
    1: "2013 की|भयानक बाढ़ ने|केदारनाथ के|पूरे शहर को|तबाह कर दिया।|तो फिर|यह मंदिर|आज भी|कैसे खड़ा है?|समय को|पीछे ले|चलते हैं।",
    2: "माना जाता है|कि शुरुआत|समुद्र तल से|साढ़े तीन|किलोमीटर ऊपर,|एक नुकीली|चट्टान से हुई।|इसके चारों ओर|नदी के पत्थर|रखकर एक|छोटा मंदिर|बनाया गया।",
    3: "लेकिन पहली ही|सर्दी में|भारी बर्फबारी|इसे ढक|लेती है,|और पत्थर|खिसक जाते हैं।|इसलिए एक|ऊँचा पत्थर|का चबूतरा|बनाया गया।",
    4: "इस पर|भारी ग्रे|पत्थर की|सिल्लियां बिछाई गईं,|जिसे अधिष्ठान|कहते हैं।|सिल्लियां फिसलें नहीं,|इसलिए कारीगरों ने|इन्हें लोहे के|क्लैम्प्स से|आपस में|लॉक कर दिया।",
    5: "अब इस|चट्टान के ऊपर|80 फीट|ऊँचा शिखर|बनाया गया।",
    6: "सामने भक्तों|के लिए|एक मंडप,|और दरवाजे|की ओर|मुख किए हुए|पत्थर के नंदी।",
    7: "हर सर्दी में|घाटी बर्फ से|ढक जाती है,|इसलिए कपाट|बंद कर|मूर्ति को|ऊखीमठ ले|जाया जाता है।",
    8: "दीवारों पर|दिखने वाली|ये बारीक खरोंचें|एक भूवैज्ञानिक|के मुताबिक|ग्लेशियर के|निशान हैं।|माना जाता है|कि मंदिर|400 साल तक|बर्फ में|दबा रहा।",
    9: "फिर आया|जून 2013।|भयानक बारिश|के बाद|ग्लेशियर झील फटी।|हज़ारों लोगों की|जान गई...|लेकिन एक|विशाल चट्टान|ठीक मंदिर|के पीछे|आकर रुक गई।",
    10: "भूवैज्ञानिकों का|मानना है|कि इसी|चट्टान ने|मंदिर को|ढाल बनकर बचाया।|बाद में|इंजीनियरों ने|पाया कि|नींव को|कोई नुकसान|नहीं हुआ।|मजबूत पत्थर,|ऊँचा चबूतरा,|और वो|एक चट्टान|जिसे किसी|इंसान ने|नहीं रखा।|यही है केदारनाथ।",
}



def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def run(args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


@lru_cache(maxsize=96)
def font(path, size, weight):
    face = ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.RAQM)
    face.set_variation_by_name(weight)
    return face


class Graphics:
    def __init__(self, config, timeline, width, height):
        if not features.check_feature("raqm"):
            raise RuntimeError("Install Pillow with libraqm for Devanagari shaping")
        self.width, self.height = width, height
        self.landscape = LAYOUT.landscape
        self.ratio = (height if self.landscape else width) / 1080
        font_path = Path(config["captions"]["font_path"])
        self.devanagari = str(font_path if font_path.is_absolute() else ROOT / font_path)
        # A full-width scrim fades smoothly from transparent into the lower frame.
        scrim_height = round(height*.36)
        u = np.linspace(0,1,scrim_height)
        opacity = np.rint(134*u*u*(3-2*u)).astype("uint8")
        self.scrim = Image.new("RGBA",(width,scrim_height),(8,10,15))
        self.scrim.putalpha(Image.fromarray(opacity[:,None]).resize(self.scrim.size))
        self.phrases = []
        for seg in timeline["segments"]:
            words = seg["words"]
            index = 0
            for phrase in PHRASES[seg["id"]].split("|"):
                tokens = phrase.split()
                group = words[index:index+len(tokens)]
                if [w["text"].strip("।.,!?…") for w in group] != [t.strip("।.,!?…") for t in tokens]:
                    raise ValueError(f"Caption wording differs from the recording at {phrase}")
                start = group[0]["start"]
                if not self.phrases:
                    start = max(.15,start)
                self.phrases.append((start,group[-1]["end"],tuple(tokens),group))
                index += len(tokens)
            if index != len(words):
                raise ValueError(f"Incomplete captions for segment {seg['id']}")
        self.starts = [phrase[0] for phrase in self.phrases]
        self.tracks = {name: {int(f): xy for f,xy in track.items()}
                       for name,track in read_json(LAYOUT.build/"hud_tracks.json").items()}
        self.fps = timeline["fps"]
        self.labels = {
            "nandi": ("NANDI", "नंदी · गर्भगृह की ओर मुख"),
            "closure": ("WINTER KAPAT CLOSURE", "शीतकाल में मूर्ति ऊखीमठ जाती है"),
            "ice": ("400 YEARS UNDER ICE", "लघु हिमयुग · 1300–1700 ई."),
            "bhim": ("BHIM SHILA", "भीम शिला · 2013 की बाढ़ का रुख मोड़ा"),
            "location": ("KEDARNATH", "केदारनाथ · उत्तराखंड"),
            "elevation": ("3,576 m", "समुद्र तल से ऊँचाई"),
            "plinth": ("PLINTH", "अधिष्ठान"),
            "clamp": ("IRON CLAMPS", "लोहे के क्लैम्प्स"),
            "height": ("~ 80 ft", "भूमि से शिखर तक"),
            "shikhara": ("SHIKHARA", "शिखर"),
            "source": ("SOURCE", "ASI archaeologist B. R. Mani, 2013"),
        }

    def px(self, n):
        return max(1, round(n*self.ratio))

    @lru_cache(maxsize=16)
    def badge(self, name):
        rows = []
        for i,text in enumerate(self.labels[name]):
            face = font(self.devanagari, self.px(42 if i == 0 else 27),
                        "Bold" if i == 0 else "Regular")
            text = text.upper() if i==0 else text
            rows.append((text,face,face.getbbox(text)))
        pad,gap = self.px(21),self.px(10)
        width = max(round((.36 if self.landscape else .61)*self.width),
                    max(b[2]-b[0] for _,_,b in rows)+self.px(80))
        height = 2*pad+gap+sum(b[3]-b[1] for _,_,b in rows)
        plate = Image.new("RGBA",(width,height),(12,15,22,214))
        draw = ImageDraw.Draw(plate)
        inset,r = self.px(18),self.px(3)
        for y in (self.px(5),height-self.px(5)-1):
            draw.line((inset,y,width-1-inset,y),fill=ANTIQUE_GOLD,width=1)
            for cx in (inset,width-1-inset):
                draw.polygon(((cx-r,y),(cx,y-r),(cx+r,y),(cx,y+r)),fill=ANTIQUE_GOLD)
        y = pad
        for i,(text,face,b) in enumerate(rows):
            x = (width-(b[2]-b[0]))//2-b[0]
            if i==0:
                shadow = Image.new("RGBA",plate.size)
                ImageDraw.Draw(shadow).text((x,y-b[1]+self.px(2)),text,font=face,fill=(0,0,0,150))
                plate.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(self.px(2))))
            draw.text((x,y-b[1]),text,font=face,fill="#FFD54F" if i==0 else "#F5F2EB")
            y += b[3]-b[1]+gap
        return plate

    def draw_badge(self,image,name,age):
        if age<=0:
            return
        plate = self.badge(name)
        progress = 1-(1-min(age/.26,1))**3
        w = max(1,round(plate.width*progress))
        h = max(1,round(plate.height*(.92+.08*progress)))
        x,y = round((self.width-w)/2),round(.125*self.height-h/2)
        box = (x,y,x+w,y+h)
        # Blur the scenery behind the translucent plate as it expands from its center.
        region = image.crop(box)
        glass = region.filter(ImageFilter.GaussianBlur(self.px(7))).convert("RGBA")
        glass.alpha_composite(plate if plate.size==(w,h) else plate.resize((w,h),Image.Resampling.LANCZOS))
        image.paste(Image.blend(region,glass.convert(region.mode),progress),box)

    @lru_cache(maxsize=96)
    def phrase_sprite(self,words,active):
        size = self.px(65)
        pad = self.px(24)
        while True:
            face = font(self.devanagari, size, "Bold")
            widths = [face.getlength(w,language="hi") for w in words]
            space = face.getlength(" ")
            width = math.ceil(sum(widths)+space*(len(words)-1))+2*pad
            if width <= self.width*(.80 if self.landscape else .89):
                break
            size -= 1
        asc,desc = face.getmetrics()
        height = asc+desc+self.px(14)
        sprite = Image.new("RGBA",(width,height))
        draw = ImageDraw.Draw(sprite)
        x = pad
        for i,(word,advance) in enumerate(zip(words,widths)):
            draw.text((x,asc+self.px(7)),word,anchor="ls",font=face,language="hi",
                      fill=GOLD if i == active else "#F8F6F0")
            x += advance+space
        result = Image.new("RGBA",sprite.size)
        alpha = sprite.getchannel("A")
        for radius,offset,opacity in ((5,4,.78),(1,2,.95)):
            shadow = Image.new("RGBA",sprite.size,(7,9,14))
            shadow.putalpha(alpha.filter(ImageFilter.GaussianBlur(self.px(radius)))
                            .point(lambda value: round(value*opacity)))
            result.alpha_composite(shadow,(0,self.px(offset)))
        result.alpha_composite(sprite)
        return result

    def draw(self,image,seg,frame,t):
        image.paste(self.scrim,(0,self.height-self.scrim.height),self.scrim)
        sid = seg["id"]
        age = (frame-seg["scene_start_frame"])/self.fps
        name = None
        start = seg["scene_start_frame"]
        if sid == 1:
            name = "location"
        elif sid == 2:
            name,start = "elevation",min(self.tracks["elevation"])
        elif sid == 4:
            # Use one safe-zone slot. Give the attribution its own reading time.
            clamp_frame = min(self.tracks["clamp"])
            source_frame = max(start,clamp_frame-round(2.2*self.fps))
            if frame >= clamp_frame:
                name,start = "clamp",clamp_frame
            elif frame >= source_frame:
                name,start = "source",source_frame
            else:
                name = "plinth"
        elif sid == 5:
            first = min(self.tracks["height"])
            cut = max(min(self.tracks["shikhara"]),(first+seg["scene_end_frame"])//2)
            name,start = ("height",first) if frame<cut else ("shikhara",cut)
        elif sid == 6 and frame in self.tracks["nandi"]:
            name,start = "nandi",min(self.tracks["nandi"])
        elif sid == 7:
            name = "closure"
        elif sid == 8 and age < 4:
            name = "ice"
        elif sid == 10 and age < 4.2:
            name = "bhim"
        if name:
            self.draw_badge(image,name,(frame-start)/self.fps)
        index = bisect_right(self.starts,t)-1
        if index >= 0:
            start,end,words,cues = self.phrases[index]
            if t < end:
                active = next((i for i,w in enumerate(cues) if w["start"] <= t < w["end"]), -1)
                sprite = self.phrase_sprite(words,active)
                settle = 1-(1-min(1,(t-start)/.14))**3
                if settle < 1:
                    scale = .94+.06*settle
                    sprite = sprite.resize(tuple(round(n*scale) for n in sprite.size),
                                           Image.Resampling.LANCZOS)
                y = round(self.height*(.86 if self.landscape else .795) - sprite.height/2 + self.px(15)*(1-settle))
                image.paste(sprite,((self.width-sprite.width)//2,y),sprite)
        return image


DISSOLVE_SECONDS = 0.35
DISSOLVE_AFTER = {1, 2, 9}  # Clean winter-to-monsoon cut at the end of Segment 8.


def transition_frames(frames):
    """Blend clean plates across the cut using end-frame holds as extra footage.
    Each input presentation time, caption cue, and frame count is preserved.
    """
    half = DISSOLVE_SECONDS / 2
    tail = []
    outgoing_hold = None
    boundary = None
    for image, segment, frame, t in frames:
        if tail and tail[-1][1]["id"] != segment["id"]:
            incoming_hold = image
            outgoing_hold = tail[-1][0]
            for outgoing, owner, source_frame, time in tail:
                alpha = max(0.0, min(1.0, (time-boundary+half)/DISSOLVE_SECONDS))
                yield Image.blend(outgoing,incoming_hold,alpha),owner,source_frame,time
            tail.clear()
        if outgoing_hold is not None:
            alpha = (t-boundary+half)/DISSOLVE_SECONDS
            if alpha < 1:
                image = Image.blend(outgoing_hold,image,max(0.0,alpha))
            else:
                outgoing_hold = None
        if segment["id"] in DISSOLVE_AFTER and t >= segment["scene_end"]-half:
            boundary = segment["scene_end"]
            tail.append((image,segment,frame,t))
        else:
            yield image,segment,frame,t
    yield from tail


def decoded_frames(timeline, mode, w, h, fps, output_end, grade):
    step = round(timeline["fps"]/fps)
    for seg in timeline["segments"]:
        src = LAYOUT.renders/mode/f"seg_{seg['id']:02d}.mp4"
        cmd = ["ffmpeg","-v","error","-i",str(src),"-vf",grade,"-pix_fmt","rgb24","-f","rawvideo","pipe:1"]
        with subprocess.Popen(cmd,stdout=subprocess.PIPE) as reader:
            first = (seg["scene_start_frame"] + step - 1) // step
            last = (seg["scene_end_frame"] + step - 1) // step
            if seg == timeline["segments"][-1]:
                last = math.ceil(output_end*fps)
            source_count = math.ceil((seg["scene_end_frame"]-seg["scene_start_frame"])/step)
            if seg["id"] == 10:
                source_count = last-first
            previous = None
            for i in range(max(source_count,last-first)):
                if i < source_count:
                    previous = reader.stdout.read(w*h*3)
                    if len(previous) != w*h*3:
                        raise RuntimeError(f"Truncated segment {src} at frame {i}")
                if i < last-first:
                    frame = seg["scene_start_frame"]+min(i,source_count-1)*step
                    im = Image.frombytes("RGB",(w,h),previous)
                    yield im,seg,frame,(first+i)/fps
            if reader.stdout.read(1) or reader.wait():
                raise RuntimeError(f"Unexpected frame count or decode error in {src}")


def picture(config, timeline, mode, graphics, output_end):
    r = config["render"][mode]
    w,h,fps = r["width"],r["height"],r["fps"]
    path = WORK/f"graded_graphics_{mode}.mp4"
    args = ["ffmpeg","-y","-v","error","-f","rawvideo","-pixel_format","rgb24","-video_size",f"{w}x{h}",
            "-framerate",str(fps),"-i","pipe:0","-an","-c:v","libx264","-preset","veryfast" if mode=="preview" else "slow",
            "-crf","19" if mode=="preview" else "15","-pix_fmt","yuv420p","-colorspace","bt709","-color_primaries","bt709",
            "-color_trc","bt709","-vf","scale=out_color_matrix=bt709",str(path)]
    with subprocess.Popen(args,stdin=subprocess.PIPE) as encoder:
        look = config["grade"]
        grade = f'eq=contrast={look["contrast"]}:saturation={look["saturation"]}'
        frames = decoded_frames(timeline, mode, w, h, fps, output_end, grade)
        for image,segment,frame,t in transition_frames(frames):
            graphics.draw(image,segment,frame,t)
            encoder.stdin.write(image.tobytes())
        encoder.stdin.close()
        if encoder.wait():
            raise RuntimeError("Video encoding failed")
    return path


def stereo_file(path,samples,sr):
    with wave.open(str(path),"wb") as wav:
        wav.setparams((2,2,sr,0,"NONE","not compressed"))
        wav.writeframes((np.clip(samples,-1,1)*32767).astype("<i2").tobytes())


def thunder_wave(q, noise, pitch, span):
    sr = 44100
    hz = np.fft.rfftfreq(len(q), 1/sr)
    spectrum = np.fft.rfft(noise)
    def band(low, high):
        mask = np.clip((hz-low)/(.15*low),0,1)*np.clip((high-hz)/(.15*high),0,1)
        samples = np.fft.irfft(spectrum*mask, n=len(q))
        return samples/max(.001, np.std(samples))

    snap, punch, rumble = band(1000,4500), band(220,600), band(65,480)
    crack = np.zeros_like(q)
    for delay, strength in ((0, .75), (.031, .37), (.082, .22)):
        age = np.maximum(0, q-delay)
        crack += strength*(1-np.exp(-age/.001))*np.exp(-age/.024)
    attack = (snap*crack + .37*punch*np.exp(-q/.062))*np.clip((.18-q)/.035,0,1)
    age = np.maximum(0,q-.12)
    phase = 2*np.pi*pitch*(69*age+29*.38*(1-np.exp(-age/.38)))
    roll = (.40*np.sin(phase)+.18*np.sin(2.1*phase)+.30*rumble)
    roll *= (1-np.exp(-age/.065))*np.exp(-age/.46)
    valley = roll.copy()
    for delay, gain in ((.35,.68),(.75,.48),(1.25,.34)):
        offset = round(delay*sr)
        if offset < len(q):
            valley[offset:] += gain*roll[:-offset]
    return attack + valley*np.clip((min(span,2.60)-q)/.20,0,1)


def synth_beds(timeline, duration, score_file):
    sr = 44100
    t = np.arange(math.ceil(duration*sr),dtype=np.float64)/sr
    rng = np.random.default_rng(5059)
    fx = np.zeros((len(t),2),dtype=np.float32)
    thunder = np.zeros_like(fx)
    for ev in read_json(LAYOUT.build/"sfx_events.json"):
        k,start = ev["type"],ev["t"]
        span = ev.get("t1",start+({"whoosh":0.35,"boulder":1.25,"clank":0.78}.get(k,0.62)))-start
        a = round(start*sr)
        q = np.arange(min(len(t)-a,round(span*sr)))/sr
        if not len(q):
            continue
        n = rng.normal(0,1,len(q))
        if k=="whoosh":
            # Translate a narrow noise band upward during the cut.
            base = np.convolve(n,np.ones(31)/math.sqrt(31),"same")
            sound = base*np.cos(2*np.pi*(450*q+4100*q*q))*np.sin(np.pi*q/span)**1.4*0.40
        elif k=="thunder":
            sound = thunder_wave(q, n, ev["pitch"], span)
        elif k=="clank":
            ring = 0.45*np.sin(2*np.pi*1800*q)*np.exp(-q/0.11)+0.27*np.sin(2*np.pi*3200*q)*np.exp(-q/0.16)
            sound = ring + 0.75*np.sin(2*np.pi*158*q)*np.exp(-q/0.066) + 0.22*n*np.exp(-q/0.013)
        elif k=="rumble":
            sound = (0.35*np.sin(2*np.pi*43*q)+0.15*np.sin(2*np.pi*66*q)+0.04*n)
            sound *= np.minimum(1,np.minimum(q,span-q)/0.25)*(0.8+0.2*np.sin(4*q))
        elif k=="pebble":
            sound = (0.26*n+0.4*np.sin(2*np.pi*900*ev["pitch"]*q))*np.exp(-q/0.033)
        else:
            decay = 0.46 if k=="boulder" else 0.15
            # Integrated exponential glide starts at 80 Hz and settles at 45 Hz.
            phase = 2*np.pi*(45*q + 35*0.065*(1-np.exp(-q/0.065)))
            hit = np.sin(phase)*np.exp(-q/decay)
            crack = (0.38*np.diff(n,prepend=0) + 0.35*np.sin(2*np.pi*760*q))*np.exp(-q/0.023)
            sound = hit*10**(3/20)+crack
        sound *= np.minimum(1,q/0.002)*np.minimum(1,(span-q)/0.012)
        pan = rng.uniform(-0.22,0.22)
        bus = thunder if k=="thunder" else fx
        bus[a:a+len(q)] += (sound * ev["gain"])[:,None] * np.array([1-pan,1+pan])*0.43
    thunder_file = WORK/"thunder_bus_v5.wav"
    stereo_file(thunder_file, .78*np.tanh(thunder), sr)
    effects = WORK/"sfx_bus_v5.wav"
    stereo_file(effects,0.78*np.tanh(fx),sr)
    bed = WORK / "ambient_score_v5.wav"
    if score_file is not None:
        fade_start = max(0, duration - .9)
        run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", score_file,
             "-map", "0:a:0", "-t", str(duration),
             "-af", f"afade=t=out:st={fade_start:.6f}:d=0.9",
             "-ar", str(sr), "-ac", "2", "-c:a", "pcm_s16le", bed])
        with wave.open(str(bed), "rb") as stream:
            if stream.getnframes() < round((duration - .05) * sr):
                raise ValueError(f"Score recording is shorter than the edit: {score_file}")
        print(f"Score source: {score_file.relative_to(ROOT)}", flush=True)
        return effects, bed, thunder_file

    resolve = timeline["segments"][-1]["scene_start"]
    blend = np.clip((t-resolve)/1.4,0,1)
    blend = blend*blend*(3-2*blend)
    swell = (0.70+0.10*np.sin(t*0.23))*np.clip(t/1.5,0,1)*np.sin(.5*np.pi*np.clip(duration-t,0,1))**2
    storm = np.clip((t-timeline["segments"][-2]["scene_start"])/2,0,1)*(1-blend)
    pad = np.zeros_like(fx)
    for channel in range(2):
        drift = 0.07*np.sin(0.34*t+channel)
        def tone(hz):
            return np.sin(2*np.pi*hz*t+drift+channel*0.16)
        root = 73.416
        # Light upper harmonics carry the score on small speakers.
        common = (0.19*tone(root)+0.12*tone(root*1.5)+0.06*tone(root*2)
                  +0.038*tone(root*5)+0.024*tone(root*7))
        minor = 0.10*tone(174.614)+storm*0.065*tone(155.563)
        major = 0.14*tone(184.997)+0.09*tone(220)+0.075*tone(293.665)
        air = np.interp(t,t[::220],rng.normal(0,0.018,len(t[::220]))) + rng.normal(0,0.006,len(t))
        pad[:,channel] = swell*(common+(1-blend)*minor+blend*major + air*(1+storm) + storm*(.07*tone(48)+.035*tone(51.1)))
    stereo_file(bed,pad,sr)
    return effects,bed,thunder_file


def check_score(source, gain):
    if not 0 < gain <= 1:
        raise ValueError("Score gain must be above zero and at most unity")
    with wave.open(str(source), "rb") as stream:
        samples = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2").astype(np.float32) / 32768
    rms = float(np.sqrt(np.mean(samples**2)))
    if not rms > 10 ** (-34 / 20):
        raise ValueError("The source score is too quiet. Check the configured music file.")
    print(f"Fixed score gain: {20*math.log10(gain):.2f} dB, "
          f"score RMS in mix: {20*math.log10(rms*gain):.2f} dBFS", flush=True)


def master(video,out,timeline,output_end,profile,levels):
    fps = profile["fps"]
    configured_source = levels.get("score_file")
    score_file = None
    if configured_source:
        score_file = (ROOT / configured_source).resolve()
        if not score_file.is_relative_to(ROOT) or not score_file.is_file():
            raise ValueError("Configured score must be an existing audio file inside the workspace")
    fx,bed,thunder = synth_beds(timeline,output_end,score_file)
    score_gain = float(levels["score_gain"])
    check_score(bed, score_gain)
    premix = WORK/"premix_v5.wav"
    mix = ("[0:a]aresample=48000,aformat=channel_layouts=stereo,equalizer=f=160:t=q:w=.85:g=2,"
           "adynamicequalizer=dfrequency=6500:tfrequency=6500:dqfactor=1.6:tqfactor=1.8:"
           "threshold=.035:mode=cutabove:range=2.5:ratio=2:attack=3:release=65,"
           f"apad=whole_dur={output_end},atrim=duration={output_end},asplit=3[voice][fxkey][thunderkey];"
           f"[1:a]volume={float(levels['effects_gain'])}[fx];"
           "[fx][fxkey]sidechaincompress=threshold=0.022:ratio=5:attack=14:release=230[duckedfx];"
           "[2:a]volume=0.68,volume=8dB,asplit=2[dry][wet];"
           "[wet][thunderkey]sidechaincompress=threshold=.012:ratio=8:attack=6:release=180[compressed];"
           "[dry][compressed]amix=weights='0.708 0.292':normalize=0[storm];"
           "[voice][duckedfx][storm]amix=inputs=3:duration=first:normalize=0[mix]")
    run(["ffmpeg","-y","-v","error","-i",ROOT/"audio/voice_master.wav","-i",fx,"-i",thunder,
         "-filter_complex",mix,"-map","[mix]","-ar","48000","-ac","2","-c:a","pcm_f32le",premix])
    # Leave headroom for intersample peaks created by AAC encoding.
    norm = "loudnorm=I=-14:TP=-2.8:LRA=11"
    stats = run(["ffmpeg","-hide_banner","-i",premix,"-af",norm+":print_format=json","-f","null","-"],
                capture_output=True,text=True).stderr
    measured = json.loads(stats[stats.rindex("{"):stats.rindex("}")+1])
    norm += "".join(f":measured_{key}={measured['input_'+key]}" for key in ("i","tp","lra","thresh"))
    norm += f":offset={measured['target_offset']}:linear=true"
    master_audio = WORK/"master.wav"
    picture_samples = round(math.ceil(output_end * fps) * 48000 / fps)
    tail = f",aresample=48000,apad=whole_len={picture_samples},atrim=end_sample={picture_samples}"
    # Add the flute after voice/effects mastering so no dialogue-driven gain
    # changes or mastering limiter can raise it during pauses.
    final_mix = (f"[0:a]{norm}{tail}[dialogue];"
                 f"[1:a]aresample=48000,volume={score_gain}[score];"
                 "[dialogue][score]amix=inputs=2:duration=first:normalize=0[mix]")
    run(["ffmpeg","-y","-v","error","-i",premix,"-i",bed,"-filter_complex",final_mix,
         "-map","[mix]","-ar","48000","-c:a","pcm_s24le",master_audio])
    temp = WORK / (out.stem + ".partial.mp4")
    run(["ffmpeg","-y","-v","error","-i",video,"-i",master_audio,"-map","0:v","-map","1:a","-c:v","copy",
         "-ar","48000","-c:a","aac","-b:a","256k","-movflags","+faststart",temp])
    from package import probe_video
    probe_video(temp, profile, output_end)
    temp.replace(out)


def preview_from_final(config, duration, destination):
    """Create the review resolution from the same fully conformed picture."""
    profile = config["render"]["preview"]
    source = LAYOUT.movie("final")
    from package import probe_video
    probe_video(source, config["render"]["final"], duration)
    fps = profile["fps"]
    frames = math.ceil(duration * fps)
    audio_samples = round(frames * 48000 / fps)
    picture = f'fps={fps}:eof_action=pass,scale={profile["width"]}:{profile["height"]}:flags=lanczos'
    temporary = WORK / "preview-from-final.part.mp4"
    run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", source,
         "-i", LAYOUT.build/"final/master.wav", "-map", "0:v:0", "-map", "1:a:0",
         "-vf", picture, "-frames:v", frames,
         "-af", f"apad=whole_len={audio_samples},atrim=end_sample={audio_samples}",
         "-c:v", "libx264", "-crf", "19", "-preset", "fast", "-pix_fmt", "yuv420p",
         "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
         "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", temporary])
    probe_video(temporary, profile, duration)
    temporary.replace(destination)


def main():
    global LAYOUT, WORK
    require_isolated(ROOT)
    cli = argparse.ArgumentParser()
    cli.add_argument("--preview",action="store_true")
    cli.add_argument("--overwrite",action="store_true")
    media_source = cli.add_mutually_exclusive_group()
    media_source.add_argument("--from-final", action="store_true", help="Derive preview from the conformed final master")
    media_source.add_argument("--reuse-picture", action="store_true", help="Remux the existing conformed picture with a fresh mix")
    add_aspect_argument(cli)
    args = cli.parse_args()
    LAYOUT = Layout(ROOT, args.aspect)
    if args.from_final and not args.preview:
        cli.error("--from-final requires --preview")
    mode = "preview" if args.preview else "final"
    WORK = LAYOUT.build/mode
    WORK.mkdir(exist_ok=True)
    out = LAYOUT.movie(mode)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists() and not args.overwrite:
        raise FileExistsError(f"{out} exists. Use --overwrite to replace it.")
    config,timeline = read_json(ROOT/"config.json"),read_json(ROOT/"timeline.json")
    config["render"] = LAYOUT.render_profiles(config)
    r = config["render"][mode]
    graphics = Graphics(config,timeline,r["width"],r["height"])
    output_end = max(timeline["total_duration"], graphics.phrases[-1][1] + 1.20)
    if args.from_final:
        preview_from_final(config, output_end, out)
    else:
        if args.reuse_picture:
            video = WORK / f"graded_graphics_{mode}.mp4"
            if not video.is_file():
                raise FileNotFoundError(f"{video} is required for --reuse-picture")
        else:
            video = picture(config,timeline,mode,graphics,output_end)
        master(video,out,timeline,output_end,r,config["audio"]["mix"])
    from package import write_subtitles
    write_subtitles(LAYOUT.subtitles, graphics.phrases)
    print(f"Wrote {out}",flush=True)


if __name__=="__main__":
    main()
