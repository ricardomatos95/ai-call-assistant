"""Print audio device indexes for INPUT_DEVICE_INDEX / OUTPUT_DEVICE_INDEX in .env."""

import pyaudio

pa = pyaudio.PyAudio()
for i in range(pa.get_device_count()):
    d = pa.get_device_info_by_index(i)
    kinds = []
    if d["maxInputChannels"] > 0:
        kinds.append("in")
    if d["maxOutputChannels"] > 0:
        kinds.append("out")
    print(f"{i:>2}  {'/'.join(kinds):<6}  {d['name']}  ({int(d['defaultSampleRate'])} Hz)")
pa.terminate()
