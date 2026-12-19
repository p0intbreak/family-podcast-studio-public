"""Streaming stereo mix. All audio inputs are mono 44.1 kHz PCM16."""
import numpy as np

# min, max, default, step
CONTROLS = {
    'speech': (-24, 6, 0, 1),
    'background': (-36, 12, 0, 1),
    'music': (-36, 12, 0, 1),
    'effects': (-36, 12, 0, 1),
    'duck': (0, 24, 9, 1),
    'fade': (0, 1500, 350, 50),
}
DEFAULTS = {key: spec[2] for key, spec in CONTROLS.items()}


def validate(values):
    return (isinstance(values, dict) and values.keys() == CONTROLS.keys()
            and all(type(values[key]) is int and values[key] in range(low, high+1, step)
                    for key, (low, high, _, step) in CONTROLS.items()))


def gain(db):
    return 10 ** (db / 20)


def frames(ms):
    return int(44100 * ms / 1000)


def ramp(n):
    return np.sin(np.linspace(0, np.pi/2, n, dtype=np.float32))**2


def stereo(clip, pan=None):
    mono = np.frombuffer(clip.raw_data, dtype='<i2').astype(np.float32)
    result = np.column_stack((mono, mono))
    if pan is not None:
        result *= (np.sqrt(1-pan), np.sqrt(1+pan))
    else:
        # Keep a direct signal on both sides, widening ambience with a short delay.
        delay = frames(13)
        result[:, 1] *= 0.75
        result[delay:, 1] += 0.25 * mono[:-delay]
    return result


class Mixer:
    def __init__(self, values):
        if not validate(values):
            raise ValueError('Недопустимые параметры микса')
        self.values = values
        self.fade = frames(values['fade'])
        self.tail = None
        self.was_speech = False

    def foreground(self, clip, track, pan=0):
        samples = stereo(clip, pan if track == 'speech' else None)
        # Speech gets only a short de-click ramp so consonants stay intact.
        n = min(len(samples)//2, self.fade, frames(4) if track == 'speech' else self.fade)
        if n:
            curve = ramp(n)[:, None]
            samples[:n] *= curve
            samples[-n:] *= curve[::-1]
        return samples * gain(self.values[track])

    def mix(self, foreground, background, speech, next_speech, final):
        """Background includes a short extra tail; only foreground duration is emitted."""
        length = len(foreground)
        if not length:
            return b''
        bed = stereo(background)
        n = min(self.fade, length//2)
        if n:
            curve = ramp(n)[:, None]
            bed[:n] *= curve
            if self.tail is not None:
                bed[:n] += self.tail[:n] * (1-curve)
            if final:
                bed[length-n:length] *= curve[::-1]
        self.tail = bed[length:length+self.fade].copy()
        bed = bed[:length]
        bed *= gain(self.values['background'])
        quiet = gain(-self.values['duck'])
        if speech:
            bed *= quiet
        elif n:
            # Release after the previous line and anticipate the following one.
            if self.was_speech and next_speech:
                # A brief interjection gap should not pump the bed back to full level.
                peak = quiet + (1-quiet) * min(1, n/self.fade)
                bed[:n] *= quiet + (peak-quiet)*curve
                bed[n:length-n] *= peak
                bed[-n:] *= quiet + (peak-quiet)*curve[::-1]
            elif self.was_speech:
                bed[:n] *= quiet + (1-quiet)*curve
            elif next_speech:
                bed[-n:] *= quiet + (1-quiet)*curve[::-1]
        self.was_speech = speech
        # Reserve headroom before the final FFmpeg loudness pass.
        return np.clip((foreground + bed) * gain(-9), -32768, 32767).astype('<i2').tobytes()
