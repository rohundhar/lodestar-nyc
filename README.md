# RentSearch

Turns the apartment alerts you already get by email into a daily list where every NYC
listing arrives pre-researched.

You keep using StreetEasy, Zillow or whatever sites you like. RentSearch reads their
alert emails each morning and, for every new listing, looks up:

- **the building** — whether it's in a FEMA flood zone (on the effective map, the
  preliminary one, both or neither, and how far away if neither), whether it has
  registered rent-stabilized units, and its open housing-code violations;
- **the surroundings** — walking times to the nearest grocery, subway (and which lines),
  coffee, deli, park and public library;
- **your commute** — door-to-door subway/bus time to up to three places you name,
  falling back to a driving time where there is no transit route (and saying which);
- **the price** — how the rent compares with the neighbourhood median for that bedroom count.

It never scrapes listing sites. It only reads your own inbox.

Everything runs on your laptop. Nothing is uploaded anywhere except the API calls it
makes to Google Maps and Claude.

---

## Status right now

This is a work in progress. Here's what you can actually do today.

| | Status |
|---|---|
| Read your alert emails and extract the listings | **Works** |
| Merge the same apartment advertised on several sites | **Works** |
| Housing-code violations, nearby places, commute times | **Works** |
| A web dashboard: table, filters, map, detail per listing | **Works** |
| Running itself automatically every morning at 7am | **Works** |
| Nearest subway, and the lines it serves | **Works** |
| Flood-zone status, and distance to the nearest zone | **Works** |
| "Building has registered rent-stabilized units" | **Works** |
| Rent vs. the neighbourhood median | **Works** — once you run *Capture the rent heatmap* |

Every dataset builder is done; `./rentsearch doctor` (Step 6) lists any you have not
built yet.

**Want to look around first, with no accounts and no API keys?** Install (Step 1), then:

```bash
make dashboard-demo
```

That fills a sample database with eight realistic listings and opens the dashboard on
them. Nothing is sent anywhere and no keys are needed. The sample data deliberately
includes listings whose checks failed, so you can see what a half-finished run looks
like.

---

## Before you start

You'll need:

- **a Mac** (this is built for macOS)
- **about 30 minutes** for first-time setup
- **a Gmail account** — the one your apartment alerts arrive at
- **two API keys**, from Google and Anthropic. Both charge per use. Expect roughly
  **5–10 cents per new listing** researched, so a busy day with 30 new listings costs
  a couple of dollars. Repeat listings in a building you've already seen are free for
  30–90 days, because the results are cached.

If a step below mentions a "terminal", that's the black-and-white Terminal app in your
Applications → Utilities folder. You can copy and paste each command.

---

## Step 1 — Install it

Open Terminal and paste these one at a time.

Install Homebrew, a tool that installs other tools. (Skip if you already have it.)

```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

Install `uv`, which manages the right version of Python for this project:

```bash
brew install uv
```

Go to the project folder and install it:

```bash
cd ~/Desktop/Projects/RentSearch
make setup
```

That last command downloads Python 3.12 and everything the project needs. It takes a
minute or two.

Check it worked:

```bash
make check
```

You should see a few hundred tests pass and `Contracts: 2 kept, 0 broken`. If so, the
software is fine and anything that goes wrong later is a settings problem.

**Two kinds of command from here on.** `make ...` installs and tests the project;
`./rentsearch ...` is the app itself. Both must be run from this folder.

---

## Step 2 — Get your three credentials

### 2a. A Gmail "app password"

Google won't let a program sign in with your normal password, so you create a separate
16-character one just for RentSearch.

1. Go to <https://myaccount.google.com/security>.
2. Turn on **2-Step Verification** if it isn't already. Google requires this before it
   will offer app passwords at all.
3. Go to <https://myaccount.google.com/apppasswords>.
4. Type `RentSearch` as the name and click **Create**.
5. Copy the 16-character password it shows you. You won't be able to see it again.

This password only lets RentSearch *read* your mail. It never marks anything as read,
never deletes anything, and never sends anything.

### 2b. A Google Maps key

This powers addresses, walking times and transit directions.

1. Go to <https://console.cloud.google.com/>.
2. Create a project (any name).
3. Enable these **three** APIs — search each by name and click Enable:
   - **Geocoding API**
   - **Places API (New)** ← make sure it's the one that says "(New)"
   - **Routes API**
4. Go to **APIs & Services → Credentials → Create credentials → API key**.
5. Copy the key.

**Do this too:** still in the Cloud Console, set a daily spending cap under
**APIs & Services → each API → Quotas**. It's the difference between a surprise of a few
dollars and a surprise of a few hundred.

### 2c. An Anthropic (Claude) key

This reads your alert emails and writes the one-line verdict on each listing.

1. Go to <https://console.anthropic.com/>.
2. Add some credit (a few dollars goes a long way here).
3. Go to **API Keys → Create Key** and copy it.

---

## Step 3 — Save your credentials

In Terminal, from the project folder:

```bash
cp .env.example .env
open -e .env
```

That opens a text file. Fill in the values you just collected, so it looks like this —
no quotes, no spaces around the `=`:

```
GMAIL_ADDRESS=you@gmail.com
GMAIL_APP_PASSWORD=abcdefghijklmnop
ANTHROPIC_API_KEY=sk-ant-...
GOOGLE_MAPS_API_KEY=AIza...
NYC_OPENDATA_APP_TOKEN=
ADMIN_PASSCODE=pick-anything
RENTSEARCH_DB=data/rentsearch.db
```

Leave `NYC_OPENDATA_APP_TOKEN` blank — it's optional and only raises a rate limit.
`ADMIN_PASSCODE` can be anything; it protects the dashboard's admin page later.

Save and close the file.

**This file is private.** It's already excluded from version control, so it won't be
committed or shared. Don't paste its contents into a chat or an email.

---

## Step 4 — Point your alerts at RentSearch

RentSearch finds **StreetEasy, Zillow and Apartments.com** alerts in your inbox
automatically. You don't have to do anything for those three.

For **any other site** — a broker's mailing list, Craigslist, Renthop — you add a Gmail
label so RentSearch knows to read them:

1. In Gmail, click the gear → **See all settings** → **Labels** → **Create new label**.
2. Name it exactly `RentSearch` (capital R, capital S).
3. Go to **Filters and Blocked Addresses** → **Create a new filter**.
4. In **From**, put the sender's address, then click **Create filter**.
5. Tick **Apply the label** and choose `RentSearch`.

You can also just apply the label by hand to any email you want researched.

Now set up the alerts themselves on the listing sites, if you haven't: search for what
you want, then save the search and ask for email alerts. RentSearch reads whatever
arrives.

---

## Step 5 — Say where you commute to

Up to three places. Each one gets a door-to-door transit time on every listing.

```bash
./rentsearch destination add "Work" "350 Fifth Ave, New York, NY 10118"
./rentsearch destination add "Gym" "Chelsea Piers, New York, NY"
```

To see or change them:

```bash
./rentsearch destination list
./rentsearch destination remove 2
```

Use a full address with the street number. If RentSearch can't find the address it will
say so rather than save something wrong.

(This moves to a Settings page in the web dashboard once that's built.)

---

## Step 6 — Check everything is wired up

```bash
./rentsearch doctor
```

This is the single most useful command when something isn't working. It checks every
credential, opens the database, checks each dataset, **logs in to Gmail**, and makes one
cheap call against each API key.

A healthy setup ends with `all checks passed`:

```
secrets
  ok  GMAIL_ADDRESS
  ok  GMAIL_APP_PASSWORD
  ok  ANTHROPIC_API_KEY
  ok  GOOGLE_MAPS_API_KEY
  ok  ADMIN_PASSCODE
  --  NYC_OPENDATA_APP_TOKEN  optional

database
  ok  /Users/you/Desktop/Projects/RentSearch/data/rentsearch.db  0 listing(s); last run: none yet

datasets
  --  flood_effective_2007.geojson  not built yet (run its setup job)
  --  flood_prelim_2015.geojson  not built yet (run its setup job)
  --  rent_stabilized.csv  not built yet (run its setup job)
  --  subway_stations.csv  not built yet (run its setup job)
  --  westegg_rents.csv  not built yet (run its setup job)
  --  neighborhood_aliases.csv  not built yet (run its setup job)

gmail
  ok  IMAP login  you@gmail.com
  --  label 'RentSearch'  not found -- only the known sites' alerts will be picked up

apis
  ok  Google Geocoding
  ok  Google Places (New)
  ok  Anthropic

all checks passed
```

Reading it:

- **`ok`** is fine. **`FAIL`** is something you need to fix. **`--`** is a note, not a
  problem.
- **The six `datasets` lines are expected right now.** They are built in Phase 2. Until
  then, flood zones, rent stabilization and the price comparison stay blank and
  everything else works. They do **not** make the command fail.
- **`label 'RentSearch' not found`** means Step 4 is incomplete. Alerts from StreetEasy,
  Zillow and Apartments.com will still be picked up; nothing else will be.
- `./rentsearch doctor --offline` skips the Gmail login and the API calls, if you just
  want to check your `.env` without spending anything.

If a credential is wrong, this is where you find out — not three minutes into a run.

---

## Step 7 — Run it

```bash
./rentsearch run
```

It reads any alerts that arrived since the last run (the first time, it looks back three
days), researches each new listing, and saves the results. Expect it to take a minute or
two, longer the first time.

While it works it shows which phase it's in and how far through:

```
Researching listings  ████████████░░░░░░░░░░░░ 31/60  · flood, violations, places, commute  · 2m14s
```

The work runs several listings at a time, so the count jumps around rather than ticking
up evenly. Add `--plain` for one line per phase instead of a live bar — which is what
the 7:00 scheduled run writes to its log.

At the end you'll get a summary like:

```
run a1b2c3d4e5f6: partial
  alerts                 2
  parsed_listings        5
  geocoded               5
  listings               4
  scanned                4
```

`listings` is lower than `parsed_listings` when the same apartment was advertised on more
than one site — that's the de-duplication working. `backlog` counts listings picked up
from an earlier run: either deferred because the run hit `max_listings_per_run`, or left
unfinished because something failed. Nothing you've already paid to research is dropped;
the next run goes back for it.

`partial` means it finished but something was incomplete; the missing datasets from
Step 6 will cause that until Phase 2 lands. `ok` means everything succeeded, and
`failed` means it couldn't start at all — almost always a wrong Gmail app password.

Run it again whenever you like. It won't re-process mail it has already seen, and
re-running the same day adds nothing.

---

## Step 8 — Look at your listings

```bash
make dashboard
```

That opens <http://localhost:8501> in your browser, showing **your** listings. It
listens on this laptop only — nobody else on your network can reach it.

To open the sample data instead, use `make dashboard-demo`.

**Home is the first thing you see.** It has four parts, top to bottom:

| Part | What it's for |
|---|---|
| **Explore** | Links to the two views of your listings: **Map View** and **List View**. |
| **Customize** | Links to **Settings** and **Admin**. |
| **Best value / Worst value** | The listings furthest below and above their neighbourhood's median rent, each with its photo and a link to the posting. |
| **Tool Update** | When the pipeline last ran, how many listings it gathered and researched, and what Claude cost. |

The RentSearch logo at the top of every page takes you back to Home, and the
**Light / Dark** switch beside it changes the theme on every page.

| Page | What it's for |
|---|---|
| **Map View** | Every apartment is a dot, coloured by how its rent compares with its neighbourhood. Hover a dot for the headline facts; **click one to select it**: it turns blue, and the map fills in with everything around it (🛒 grocery, 🚇 subway, ☕ coffee, 🥪 deli, 🌳 park, 📚 library, 🎯 your destinations), with the full research beside it. |
| **List View** | The full table, with filters down the side. Each address links to the posting. Walk, grocery and commute times are shaded green, yellow and red for near, ok and far, and the Flag column spells out anything worth knowing. Below it, the full research for any listing, with its photo. |
| **Settings** | Your commute destinations, and the near/ok/far thresholds (set in `config.yaml`). |
| **Admin** | Run the pipeline, re-scan, check the datasets, download CSVs, read job logs. |

Places on the map are shown by their emoji alone, never by colour: seven colours can't be
told apart reliably by someone with colour-blindness, but a cart, a train and a tree can.

The Admin page is protected by the `ADMIN_PASSCODE` from your `.env`. That's protection
against mis-clicks, not against attackers; it's fine on a laptop, but don't put this
dashboard on the open internet.

### Where your data lives

Everything is in one file: `data/rentsearch.db`. Nothing leaves your laptop except the
API calls to Google and Anthropic.

### Moving to another computer

The datasets in `data/static/` come with the code, so a new machine needs only two
things from the old one: `.env` and the database.

```
# on the old machine (safe while the worker is running)
make export-db                       # writes data/exports/rentsearch-<time>.db

# on the new machine
git clone <repo> && cd RentSearch && make setup
# copy .env into the project folder, and the exported .db file anywhere
make import-db FILE=path/to/rentsearch-<time>.db
make dashboard
```

Don't copy `data/rentsearch.db` by hand: recent changes sit in a separate
`rentsearch.db-wal` file, and a copy without it opens fine but is quietly missing
them. `export-db` writes one complete file. `import-db` refuses to run while the
worker is running, and keeps any database it replaces as `rentsearch.db.bak-<time>`.

The two copies are independent afterwards, not kept in sync. Install the morning
job (Step 9) on only one machine, or both will read the same alerts every morning.

---

## Step 9 — Have it run every morning

Right now you run it by hand. To have it run at 7:00 each morning instead:

```bash
./launchd/install.sh
```

That installs two background jobs: one keeps the worker alive so the dashboard's buttons
actually do something, and one runs the pipeline at 7:00. If the laptop is asleep at
7:00, macOS runs it when you next open the lid.

```bash
./launchd/install.sh status      # are they running?
./launchd/install.sh uninstall   # stop and remove them
```

Logs land in `data/logs/`.

Without this, the dashboard's Admin buttons will queue a job and then sit at "queued"
forever, because nothing is there to run it. If you'd rather not install the background
jobs, run `make worker` in a spare terminal while you use the dashboard.

---

## The datasets

Each has a button on the Admin page.

| Dataset | Unlocks | Status |
|---|---|---|
| MTA subway stations | Nearest station, its lines, the walk to it | **Done** |
| FEMA flood maps (effective + preliminary) | Flood-zone status and distance | **Done** |
| Rent-stabilized building lists | "Building has registered rent-stabilized units" | **Done** |
| West Egg rent heatmap | Rent vs. the neighbourhood median | **Done** |

**After building a dataset, run the matching "Fill in …" job** — *Fill in building
data* for the flood maps, *Fill in subway data* for the stations, *Fill in rent
comparisons* for the heatmap — to add it to listings you already have. Building the dataset only puts the file on disk; the listings
were researched before it existed, and re-researching them from scratch would pay the
Claude agent again for answers it already got right. The fill-in jobs add just the
missing piece, which costs a few cents instead of a few dollars.

**How the rent heatmap is captured.** The West Egg page ships its data inside the HTML:
every rented listing behind the map, each neighbourhood's outline, and its own 1BR
figures. So *Capture the rent heatmap* is one ordinary page download, with no browser
involved. For each neighbourhood and bedroom count it takes the median of the rentals
inside the outline. Where there are fewer than 10 of those, it widens the circle (staying
in the same borough), then falls back to the borough-wide median. Each figure records how
many rentals it came from, and the detail view says so. Staten Island has only a few dozen
rentals behind the map, so its figures are borough-wide. Before installing anything, the
job checks its 1BR figures against the ones West Egg publishes.

If West Egg redesigns the page and the built-in reading no longer works, the job asks
Claude to work out the new layout. Claude never supplies a number, only directions for
where the data now sits, and those directions must pass the same checks before anything
is installed. If they fail, the job stops at *needs manual* and leaves the old table in
place. Re-run the capture when the map shows a new period, then *Fill in rent comparisons*.

---

## If something goes wrong

| What you see | What it means |
|---|---|
| `make: command not found` | You're not in the project folder. Run `cd ~/Desktop/Projects/RentSearch` first. |
| `No module named 'rentsearch'` | Run `make setup` again. Always use `make ...` or `./rentsearch ...`, never `uv run ...` directly — see the note below. |
| run ends `failed`, mentions `imap` | The Gmail app password is wrong, or 2-Step Verification is off. Redo Step 2a. |
| `GOOGLE_MAPS_API_KEY is not set` | `.env` is missing or misspelled. Check Step 3. |
| `REQUEST_DENIED` or `INVALID_ARGUMENT` from Google | One of the three APIs isn't enabled, or the key is restricted. Redo Step 2b, checking you enabled **Places API (New)**. |
| `0 alerts` every time | No alert mail has arrived since the last run, or other sites' mail isn't labelled `RentSearch`. Check Step 4. |
| Commute columns are empty | No destinations saved. See Step 5. They fill in on the *next* run after you add one. |
| A commute shows a 🚗 | Google found no transit route at that time, so that figure is a drive. A walking time is never shown for a commute. |
| Clicking a dot does nothing | Click the dot itself, not the space beside it. If it still does nothing, reload the page. |
| Flood / stabilization / price comparison blank | Expected until Phase 2. See Step 6. |
| An Admin job sits at "queued" forever | Nothing is running it. Start `make worker`, or install the background jobs (Step 9). |
| The dashboard says "no researched listings yet" | Nothing has run yet, or the run found no new mail. Try `./rentsearch run`, or `make dashboard-demo` to look around with sample data. |
| The dashboard shows listings you don't recognise | You're pointed at the sample database. `RENTSEARCH_DB` in `.env` should be `data/rentsearch.db` for your real listings. |
| Admin page asks for a passcode you don't know | It's `ADMIN_PASSCODE` in your `.env`. |

**Why `make` and `./rentsearch`, not `uv run`:** `uv run` re-installs as it goes, and in
doing so macOS marks a file hidden that Python then ignores — which breaks
`import rentsearch`. Both wrappers work around it. If you've already hit this,
`make unhide` fixes it.

---

## Command reference

Run all of these from the project folder.

| Command | What it does |
|---|---|
| `make setup` | Install everything. Re-run after changing dependencies. |
| `make dashboard` | Open the dashboard on your real listings. |
| `make dashboard-demo` | Open it on sample data — no API keys needed. |
| `make worker` | Run queued jobs until you stop it. Needed for the Admin page's buttons, unless you installed the background jobs. |
| `make check` | Run the test suite and the layer check. Needs no keys or network. |
| `./rentsearch doctor` | Check every credential, the database and the datasets. |
| `./rentsearch doctor --offline` | The same, skipping anything that needs the network. |
| `./rentsearch run` | One pipeline run, through the job queue. Shows a progress bar. |
| `./rentsearch run --plain` | The same, one line per phase instead of a bar. |
| `./rentsearch run --direct` | One run, skipping the queue. For debugging only — it can overlap the 7:00 run. |
| `./rentsearch rescan <listing-id>` | Research one listing again, ignoring every cache. |
| `./rentsearch destination list` | Show your commute destinations. |
| `./rentsearch destination add "Name" "Address"` | Add or update one. |
| `./rentsearch destination remove <id>` | Remove one. |
| Admin → *Fill in building data* / *Fill in subway data* | After a dataset is built, add it to existing listings without re-paying for the rest. |
| `./rentsearch demo-db` | Rebuild the sample database. |
| `make export-db` | Save the database to one file in `data/exports/`, to move to another computer. `./rentsearch export-db -o <path>` picks the place. |
| `make import-db FILE=<file>` | Replace the database with an exported file; the old one is kept as a `.bak`. |
| `./rentsearch worker --fake` | Complete queued jobs instantly without doing the work. For working on the interface. |
| `./launchd/install.sh` | Make it run every morning. Also `status` and `uninstall`. |

---

## For developers

- `CLAUDE.md` is the repository map; `core/CLAUDE.md` and `dashboard/CLAUDE.md` cover
  each package.
- `Documents/Design Doc.pdf` and `Documents/Technical Spec.pdf` are the authoritative design.
- `make check` runs the offline test suite and the layer-boundary contract. The suite
  needs no API keys and no network.
- `make test-live` runs the tests that do hit real services.
- Places where the implementation knowingly departs from the Technical Spec are marked
  `# SPEC:` in the source, with the reason.
