"""tai42-tools-elevenlabs — ElevenLabs speech-to-text tool for the TAI ecosystem.

An opt-in, manifest-loaded tool that takes the address of a sound file and returns
the text spoken in it. Nothing here is imported at package import time: the tool
module registers its tool through the global ``tai42_app`` handle and is loaded by
the host via the manifest's ``tools[].module`` field.
"""
