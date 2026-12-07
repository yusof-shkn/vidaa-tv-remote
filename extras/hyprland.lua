-- Hyprland (Lua config, 0.57+): SUPER+D opens the keyboard remote, full screen.
hl.bind("SUPER + D", hl.dsp.exec_cmd("~/.local/bin/tv-remote-window"), { description = "TV remote" })
hl.window_rule({ name = "tv-remote", match = { class = "(tv-remote)" }, fullscreen = true })

-- Older hyprland.conf setups: bind SUPER+D to `exec ~/.local/bin/tv-remote-window` and add a
-- fullscreen window rule for the window class `tv-remote`, in the syntax your version uses.
