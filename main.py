import datetime
import glob
import hashlib
import json
import os
import time
import uuid
from datetime import datetime

import requests
from icalendar import Calendar, Event


class HolidayManager:
    TIMEOUT = (5, 15)
    MAX_ATTEMPTS = 4
    RETRYABLE_STATUS = {429, 500, 502, 503, 504}

    def __init__(self):
        self.api = "https://apis.data.go.kr/B090041/openapi/service/SpcdeInfoService/getRestDeInfo"
        self.data_dir = "data"
        os.makedirs(self.data_dir, exist_ok=True)

    def request_holidays(self, params):
        for attempt in range(self.MAX_ATTEMPTS):
            try:
                response = requests.get(
                    self.api,
                    params=params,
                    timeout=self.TIMEOUT,
                    allow_redirects=False,
                )
            except requests.exceptions.SSLError:
                raise RuntimeError("Holiday API TLS verification failed") from None
            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
            ) as exc:
                reason = type(exc).__name__
            except requests.exceptions.RequestException:
                raise RuntimeError("Holiday API request failed") from None
            else:
                if response.status_code == 200:
                    return response
                if response.status_code not in self.RETRYABLE_STATUS:
                    raise RuntimeError(f"Holiday API HTTP {response.status_code}")
                reason = f"HTTP {response.status_code}"

            if attempt == self.MAX_ATTEMPTS - 1:
                raise RuntimeError(
                    f"Holiday API failed after {self.MAX_ATTEMPTS} attempts: {reason}"
                ) from None

            delay = 2**attempt
            print(
                f"Holiday API request failed: {reason}. Retrying in {delay}s "
                f"({attempt + 1}/{self.MAX_ATTEMPTS})",
                flush=True,
            )
            time.sleep(delay)

    def fetch_holiday_list(self, year):
        api_key = os.getenv("HOLIDAY_API_KEY")
        if not api_key:
            raise RuntimeError("HOLIDAY_API_KEY is not set")

        params = {
            "solYear": year,
            "ServiceKey": api_key,
            "_type": "json",
            "numOfRows": "100",
        }
        response = self.request_holidays(params)

        try:
            payload = response.json()["response"]
            if payload["header"]["resultCode"] != "00":
                raise ValueError("API returned an error")

            body = payload["body"]
            total_count = int(body["totalCount"])
            holidays = body["items"]["item"]
            if isinstance(holidays, dict):
                holidays = [holidays]

            if (
                not isinstance(holidays, list)
                or not holidays
                or len(holidays) != total_count
            ):
                raise ValueError("Incomplete holiday data")

            for holiday in holidays:
                date_str = str(holiday["locdate"])
                if len(date_str) != 8 or not date_str.isascii() or not date_str.isdigit():
                    raise ValueError("Invalid holiday date")
                date = datetime.strptime(date_str, "%Y%m%d")
                if date.year != year:
                    raise ValueError("Unexpected holiday year")

                name = holiday["dateName"]
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("Invalid holiday name")

        except (KeyError, ValueError, TypeError, OverflowError):
            raise RuntimeError(f"Invalid holiday API response for {year}") from None

        return holidays

    def format_holidays(self, holidays):
        formatted = {}

        for holiday in holidays:
            date_str = str(holiday["locdate"])
            formatted_date = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"

            if formatted_date not in formatted:
                formatted[formatted_date] = []
            formatted[formatted_date].append(holiday["dateName"])

        return formatted

    def save_json(self, data, year):
        filename = os.path.join(self.data_dir, f"{year}.json")
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return filename

    def load_json(self, filename):
        with open(filename, "r", encoding="utf-8") as f:
            return json.load(f)

    def cleanup_old_files(self):
        current_year = datetime.now().year
        removed = False
        for file in glob.glob(os.path.join(self.data_dir, "*.json")):
            year = int(os.path.basename(file).split(".")[0])
            if year < current_year - 2:
                os.remove(file)
                removed = True
        return removed

    def generate_ics(self):
        # Create calendar
        cal = Calendar()
        cal.add("version", "2.0")
        cal.add("prodid", "-//daehyeoni//holidays-kr//KO")
        cal.add("x-wr-calname", "대한민국의 공휴일")
        cal.add("x-wr-timezone", "Asia/Seoul")
        cal.add("x-wr-caldesc", "https://github.com/daehyeoni/holidays-kr")

        # Load all JSON files
        all_holidays = {}
        for file in sorted(glob.glob(os.path.join(self.data_dir, "*.json"))):
            year_data = self.load_json(file)
            all_holidays.update(year_data)

        # Sort dates and create events
        for date in sorted(all_holidays.keys()):
            date_obj = datetime.strptime(date, "%Y-%m-%d")

            for summary in all_holidays[date]:
                event = Event()
                event.add("summary", summary)
                event.add("dtstart", date_obj.date())

                # Generate a unique, deterministic UUID for each holiday
                # Using combination of date and holiday name to ensure consistency
                uid = uuid.uuid5(uuid.NAMESPACE_DNS, f"holiday-kr-{date}-{summary}")
                event.add("uid", str(uid))

                event.add("class", "PUBLIC")
                event.add("transp", "TRANSPARENT")

                cal.add_component(event)

        # Write to file
        with open("holidays.ics", "wb") as f:
            f.write(cal.to_ical())

    def calculate_hash(self, filename):
        with open(filename, "rb") as f:
            return hashlib.md5(f.read()).hexdigest()

    def process_holidays(self):
        current_year = datetime.now().year
        years = [current_year, current_year + 1]
        pending_updates = {}

        for year in years:
            holidays = self.fetch_holiday_list(year)
            formatted_data = self.format_holidays(holidays)
            if not formatted_data:
                raise RuntimeError(f"Empty holiday data for {year}")

            filename = os.path.join(self.data_dir, f"{year}.json")
            if os.path.exists(filename):
                existing_data = self.load_json(filename)
                removed_dates = existing_data.keys() - formatted_data.keys()
                if removed_dates:
                    raise RuntimeError(
                        f"Unexpected holiday removal in {year}: {sorted(removed_dates)}"
                    )
                if existing_data == formatted_data:
                    continue

            pending_updates[year] = formatted_data

        # Do not modify any files until both years have been fetched and validated.
        for year, data in pending_updates.items():
            self.save_json(data, year)

        removed = self.cleanup_old_files()
        if pending_updates or removed or not os.path.exists("holidays.ics"):
            self.generate_ics()
            return True
        return False


def main():
    manager = HolidayManager()
    changes = manager.process_holidays()
    if changes:
        print("Changes detected and new ICS file generated")
    else:
        print("No changes detected")


if __name__ == "__main__":
    main()
