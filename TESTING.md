# Live checks

Use a separate user session without another soundboard installed. Disconnect from calls, use headphones at low volume and use audio you own. Record the original input with `pactl get-default-source`.

1. Run the tests, doctor and install commands in the README. Confirm the service stays inactive until started.
2. Start the board. Confirm the virtual source becomes default, the overlay connects and status shows 256 bindings and complete stereo routes.
3. Assign different clips to slot 1 in each bank. Switch banks, verify the overlay and try Shift + keypad 1. Test pause and stop.
4. Monitor the virtual input locally. Toggle the voice route. Confirm that voice stops while clips continue. Change local and send levels separately.
5. Play different audio in two unrelated applications. Focus the first, wait five seconds, start recording, switch focus, then finish. Listen to the saved WAV. Check pre-roll and that the second application was excluded.
6. Stop the board. Confirm the original default input returns, keypad shortcuts release and the virtual devices disappear. Repeat with the physical microphone muted before startup. Check master mute and unmute behaviour before joining any call.
7. Set a specific display in devices.json. Restart and verify the overlay appears on that display. Check a Bluetooth output separately if available.
8. Uninstall in the test session. Confirm assignments, volume settings and recordings remain.
