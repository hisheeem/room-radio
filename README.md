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

The Pi can serve this same page at `https://panelpi.local/`, with a Lights tab. Swipe sideways: main page, lights, to-do. The GitHub Pages copy has no Lights tab, because a public page can't reach devices at home.

On the Pi:

    curl -fL https://github.com/hisheeem/room-radio/archive/refs/heads/pi-hub.tar.gz | tar xz
    sudo bash room-radio-pi-hub/pi/install.sh

It asks for the MQTT login and a GitHub token once, and prints a hub code. The token needs read-only Contents access to `room-feed` and nothing else. You can skip it; the to-do list still works without the morning's items. Run it again to update. Nothing secret is in this repo: the MQTT password, hub code and certificate key stay in `/etc/room-hub` on the Pi.

Devices are listed in `pi/devices.json`. A plug's `id` is its Tasmota topic. `all_off` decides whether All off includes it. `art` picks its drawing: `floor`, `table`, `strip`, `stick` or `candle`.

The to-do list lives in `/var/lib/room-hub` on the Pi. Checking something off there does not change the Weekly To-Do app.

The ESP32 panel can control the Govee light over MQTT too: publish `ON`, `OFF`, `TOGGLE` or `1` to `100` to `room/govee/set`. Its state comes back on `stat/govee/POWER`.
