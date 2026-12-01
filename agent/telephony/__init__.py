"""Phone calls through Asterisk (phase 3).

Asterisk places the call (AMI Originate). When the other side answers, its dialplan runs
AudioSocket(), which opens a TCP connection to us and streams the call audio both ways
(8 kHz 16-bit mono). audiosocket.AudioSocketTransport turns that into a Pipecat transport, so the
same pipeline that talks through your Mac's mic and speakers talks through a phone call instead.
"""
