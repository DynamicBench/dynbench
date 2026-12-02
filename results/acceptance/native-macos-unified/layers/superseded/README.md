# mac-desktop v1 (superseded, kept as a real result)

Build succeeded (auto-login works: boot check reached Dock/Finder in 93.5 s), but the boot-check
screenshot showed two defects that would contaminate agent episodes:
1. TextEdit reopened a window "draft.txt / This is a draft." restored from the mac-base install
   session (window restoration), i.e. a finished-looking state of the TextEdit task.
2. A "The disk you attached was not readable by this computer" dialog for the 64 MiB unformatted
   BaseSystem.img stub that docker-osx always attaches.
v2 recipe adds: window-restoration off + saved state cleared, and the stub formatted FAT32 (DYNAUX,
noauto in fstab); the formatted stub becomes the layer's aux BaseSystem.img.

# mac-desktop v2 (superseded, kept as a real result)

Build finalised; the unreadable-disk dialog is gone (formatted stub works). The boot check still
showed TextEdit with draft.txt open. Diagnosis on a throw-away overlay: ~/Documents/draft.txt
("This is a draft.", left from the mac-base install session) existed in the base disk, and the
ByHost loginwindow plist still listed TextEdit in TALAppsToRelaunchAtLogin (rm of the plist was
undone by cfprefsd). v3 clears the list with `defaults -currentHost write` and removes leftover
user documents; the boot check now also asserts no TextEdit process and an empty ~/Documents.
Task setup already deleted draft.txt before every episode, so this did not change verdicts, but it
would have shown a solved-looking screen to the model.

# mac-desktop v3a (real build failure, kept)

Recipe step `clean-user-files` failed (rc=0 but expected output missing): the guest login shell is
zsh, where `rm -f ~/Documents/*.rtf` with no match aborts the whole command line. The unfinalised
layer disk was discarded. v3 uses glob-free `find ... -delete`.
