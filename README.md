# Tidy Sidebar Tabs

A Blender add-on for organizing a crowded sidebar (N-panel) into a smaller number of customizable, searchable tabs.

## Features

- Discovers registered sidebar panels from installed add-ons.
- Organizes tabs into user-defined groups, with nested collapsible sections or a flat layout.
- Searches by tab name, add-on name, and panel title.
- Supports the 3D Viewport, node editors, Image Editor, Video Sequencer, and Movie Clip Editor.
- Rescans when new add-ons are enabled and restores original panel locations when disabled.

## Installation

1. Download [`tidy_sidebar_tabs.py`](tidy_sidebar_tabs.py).
2. In Blender, open **Edit > Preferences > Add-ons**.
3. Choose **Install** (or **Install from Disk**, depending on your Blender version), select the Python file, and enable **Tidy Sidebar Tabs**.
4. Open its preferences, select an editor, create or rename groups, and assign sidebar tabs to them.

## Project background

This tool was created for my personal 3D production workflow to reduce clutter caused by multiple Blender add-ons. I defined the workflow requirements and desired functionality, with Claude assisting in the Python implementation using Blender's `bpy` API.

Version: 1.3.0. The source declares Blender 3.0 as its minimum version; compatibility may vary with Blender versions and other installed add-ons.
