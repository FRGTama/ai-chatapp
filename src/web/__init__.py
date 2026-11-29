"""Swappable HTTP layers for the group chat.

Each module exposes `serve(service)`, where `service` is groupchat.ChatService. The layers
only translate HTTP to service calls; all chat logic lives in groupchat.py. Pick one with
"web" in the groupchat section of config.json.
"""
