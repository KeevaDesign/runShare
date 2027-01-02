# Running dashboard and share cards

Make your own running dashboard from your Garmin data, then create images and videos of your runs.

Everything runs on your computer. Your data is only saved in a folder next to the scripts, and nothing is uploaded.

## What you need

- Python 3.10 or newer
- A Garmin personal API key. Create one at https://connect.garmin.com/app/settings/personalApiToken and keep it private.
- Chrome, Edge or Safari to view the dashboard and record videos

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Save your API key in a file that only you can read (it is never stored in this folder):

```sh
mkdir -p ~/.config/garmin
printf %s 'YOUR_KEY_HERE' > ~/.config/garmin/connect-personal-api-key
chmod 600 ~/.config/garmin/connect-personal-api-key
```

Replace `YOUR_KEY_HERE` with your key. Do not paste it into a shared place.

## Create your dashboard

```sh
.venv/bin/python export_runs.py --year 2026     # downloads your runs and GPS tracks
.venv/bin/python make_dashboard.py --year 2026  # builds the dashboard
```

Open `garmin-runs-2026/dashboard.html` in your browser. Both commands default to the current year if you leave out `--year`.

From the dashboard you can:
- **Year in sport:** pick runs and make a video of them.
- **Create recap:** tap runs to combine them, then make a video.
- **Latest activity:** pick runs and make a single image in the card layout. You can choose the photo, colours, font, which parts show (title, run data, route map, elevation, heart rate, pace), and move or resize each part.

## Share a card or video

1. Open `garmin-runs-<year>/dashboard.html` and click **Latest activity**, or **Create recap** to pick several runs.
2. Pick the runs and click **Generate single image** (a card) or **Generate video**.
3. On the card, use the toolbar to change the photo, font, colours, and which parts show. Drag a part to move it, or drag its corner to resize it.
4. Click **Download image** or the video's download link.

Videos are recorded at 3 Mbps, so a 30-second video is about 10 MB.

## Privacy

- The folder `garmin-runs-<year>/` holds your activities and GPS tracks, and `dashboard.html` embeds all of them. Do not share that folder or the HTML file.
- The `.gitignore` file keeps these folders out of version control.

## Notes

- Heart rate, pace and elevation graphs only appear when your device recorded them.
- Icons are from [Lucide](https://lucide.dev) under the ISC licence (see `icons/lucide/LICENSE`).

## Hosted page (optional)

`make_dashboard.py --site` also writes `site/index.html`, a copy of the dashboard with no data built in. It can be hosted as a static site (for example on Vercel with the root directory set to `site`). Each visitor then:

1. Requests their data export from Garmin, which arrives as a zip.
2. Drops that zip on the hosted page.

The zip is read in the browser only. The page sends nothing to a server and never asks for a Garmin key. The zip contains all of the person's Garmin health data, so keep it private.

Anyone who prefers the terminal can run `zip_to_dashboard.py --export-dir <unzipped folder>` instead. It writes `garmin-runs-<latest year>/dashboard-data.json`, which the hosted page also accepts.
