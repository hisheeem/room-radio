# Room radio

A full-screen display for whatever Spotify is playing, made for an iPad on a stand.
The cover and a clock sit on a tan panel, with the title and a radio tuning scale on walnut below.
When nothing is playing, the clock takes over. From 1 to 8 am it dims to a dark clock. Colours follow the device's light or dark setting.
Weather comes from [Open-Meteo](https://open-meteo.com), set to Charlotte.

In the morning it shows a short recap, from a private file that this repository doesn't hold.

Tap for controls, drag the scale to seek.

Open the page, add it to the Home Screen, open it from there and follow the steps.
It needs a Client ID from a Spotify developer app. Sign-in happens in the browser, and nothing is sent anywhere but Spotify.

Apple devices use their own system font. Others use Inter, under the SIL Open Font License (see `inter-LICENSE.txt`).

## Room hub (runs on the Raspberry Pi)

The Pi can serve this same page at `https://panelpi.local/`, or at its own address (`https://192.168.68.97/`) for when a device can't look up the name, with a Lights tab. Swipe sideways: main page, lights, to-do, timer. The GitHub Pages copy has no Lights tab, because a public page can't reach devices at home.

On the Pi:

    curl -fL https://github.com/hisheeem/room-radio/archive/refs/heads/pi-hub.tar.gz | tar xz
    sudo bash room-radio-pi-hub/pi/install.sh

It asks for the MQTT login and a GitHub token once, and prints a hub code. The token needs Contents: Read and write on `room-feed` and nothing else. You can skip it; the to-do list still works without the morning's items. The hub shows "Update ready" when this branch has something new. Tapping it installs the update, and puts the old version back if the new one doesn't answer. You can also run the two commands again. Nothing secret is in this repo: the MQTT password, hub code and certificate key stay in `/etc/room-hub` on the Pi.

Devices are listed in `pi/devices.json`. A plug's `id` is its Tasmota topic. `all_off` decides whether All off includes it. `art` picks its drawing: `floor`, `table`, `strip`, `stick` or `candle`.

The to-do list lives in `/var/lib/room-hub` on the Pi. Changes go to `hub.json` in the private `room-feed` repo, and a scheduled Claude task copies them to and from the Weekly To-Do app with `sync.py`.

Scenes are in `pi/scenes.json`: `true`, `false`, or a brightness from 1 to 100 for the Govee. `off_in` turns everything off after that many minutes.

`manual` marks a device with its own power button, like the candle warmer. The plug can cut its power but can't press its button, so the page checks the plug's power meter to see if it's really on.

The ESP32 panel can control the Govee light over MQTT too: publish `ON`, `OFF`, `TOGGLE` or `1` to `100` to `room/govee/set`. Its state comes back on `stat/govee/POWER`.

On the main page, tap the clock to switch between the music and the big clock. The big clock stays until you tap it again or tap the now-playing tab. Press and hold the clock for the morning brief.

With nothing playing, tapping the clock opens the record wall: six playlists or albums (press and hold one to swap it) and the daily album pick at the end. The page is its own Spotify player through the Web Playback SDK, which needs Premium, so the Spotify app doesn't have to be open. The six are saved in `/var/lib/room-hub` on the Pi. The daily pick comes from `album.json` in `room-feed`.

The big window view shows the real planes around Uptown, in the direction they really are. The Pi gets positions from [adsb.fi](https://adsb.fi) and routes from [adsbdb](https://www.adsbdb.com), only while the view is on screen. Both are free for personal use. The view is drawn looking north from the south side, with a wide lens for the sky, so planes over the airport are at the left edge. Routes can be out of date, so one only shows if it fits what the plane is doing.

### Jarvis

Tap the mic in the corner and talk. It stops listening when you go quiet, answers out loud from the notes, the morning feed's calendar and the web, and can use the lights, scenes, to-dos, timer and music. Tap again to cancel. The button only shows once the Pi has its keys:

    sudo bash /opt/room-hub/jarvis-setup.sh

It asks for an Anthropic key, an OpenAI key (speech to text only) and a GitHub token with Contents: Read-only on `journal-vault`. They stay in `/etc/room-hub/config.json`. The Pi downloads only the note folders listed in `pi/jarvis.py`; the journal, reviews, prompts and inbox are never fetched, and day notes lose anything quoted from the journal. Recordings are not saved.
