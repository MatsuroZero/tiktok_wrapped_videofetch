# Tiktok Wrapped Video Fetcher
Uses your tiktok's user_data_tiktok.json and gathers all the videos in it and sorts them out by most watched, then it fetches all the tags,descriptions,creators, and etc of those videos and saves it all in a .csv file. stuff like viewed,reposted,saved,liked, and etc. Vibecoded with Claude. You can have up to 16 workers and change their pause time.
The script is defaulted to 2026, you can still modify that in "
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("export")
    ap.add_argument("--year", default="2026")"
