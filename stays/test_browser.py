"""The Stays form in a real browser: checkout follows the arrival date."""
import os
import pathlib
from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client, tag
from django.urls import reverse

from stays import availability, store
from stays.models import Booking

# Set STAYS_SHOTS to a directory to keep screenshots of the form.
SHOTS = os.environ.get("STAYS_SHOTS")
SIZES = {"screen": (1920, 1080), "phone": (390, 844)}


def day(n):
    """n days after a base two months out, so the stays here are always upcoming."""
    return date.today() + timedelta(days=60 + n)


def iso(n):
    return day(n).isoformat()


@tag("selenium")
class CheckoutFollowsArrivalTests(StaticLiveServerTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from selenium import webdriver

        options = webdriver.ChromeOptions()
        for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                    "--window-size=1920,1080", "--force-device-scale-factor=1"):
            options.add_argument(arg)
        cls.driver = webdriver.Chrome(options=options)

    @classmethod
    def tearDownClass(cls):
        cls.driver.quit()
        super().tearDownClass()

    def setUp(self):
        from django.contrib.auth.models import User

        for name in ("publish_async", "maybe_publish_async"):
            p = patch.object(availability, name)
            p.start()
            self.addCleanup(p.stop)
        client = Client()
        client.force_login(User.objects.create_user("admin", password="pw", is_staff=True))
        self.driver.get(self.live_server_url + "/")
        self.driver.delete_all_cookies()
        self.driver.add_cookie({"name": "sessionid", "value": client.cookies["sessionid"].value,
                                "path": "/"})
        self.driver.set_window_size(*SIZES["screen"])

    def open_page(self):
        self.driver.get(self.live_server_url + reverse("stays"))
        self.driver.execute_script("document.getElementById('st-new').open = true;")

    def new_form(self):
        from selenium.webdriver.common.by import By
        return self.driver.find_element(By.CSS_SELECTOR, "#st-new form")

    def field(self, form, name):
        from selenium.webdriver.common.by import By
        return form.find_element(By.NAME, name)

    def pick(self, el, value):
        # What a pick in the date picker does: set the value, then fire input and change.
        self.driver.execute_script(
            "arguments[0].value = arguments[1];"
            "arguments[0].dispatchEvent(new Event('input', {bubbles: true}));"
            "arguments[0].dispatchEvent(new Event('change', {bubbles: true}));", el, value)

    def shot(self, name):
        if not SHOTS:
            return
        out = pathlib.Path(SHOTS)
        out.mkdir(parents=True, exist_ok=True)
        for size, (w, h) in SIZES.items():
            self.driver.set_window_size(w, h)
            self.driver.execute_script(
                "document.querySelector('#st-new').scrollIntoView({block: 'start'});")
            self.driver.save_screenshot(str(out / f"{name}-{size}.png"))
        self.driver.set_window_size(*SIZES["screen"])

    def test_picking_arrival_sets_checkout_to_the_next_day(self):
        self.open_page()
        form = self.new_form()
        checkout = self.field(form, "checkout_date")
        self.assertEqual(checkout.get_attribute("value"), "")
        self.field(form, "guest").send_keys("Smiths")
        self.pick(self.field(form, "arrival_date"), iso(0))
        self.shot("arrival-picked")
        self.assertEqual(checkout.get_attribute("value"), iso(1))
        # The picker opens on the arrival day, not today: same-day stays are allowed.
        self.assertEqual(checkout.get_attribute("min"), iso(0))

        # A later checkout is left alone; so is a same-day one.
        self.pick(checkout, iso(5))
        self.pick(self.field(form, "arrival_date"), iso(2))
        self.assertEqual(checkout.get_attribute("value"), iso(5))
        self.assertEqual(checkout.get_attribute("min"), iso(2))
        self.pick(self.field(form, "arrival_date"), iso(5))
        self.assertEqual(checkout.get_attribute("value"), iso(5))
        self.assertTrue(self.driver.execute_script("return arguments[0].checkValidity();", checkout))
        # An arrival after the checkout moves it to the next day.
        self.pick(self.field(form, "arrival_date"), iso(6))
        self.assertEqual(checkout.get_attribute("value"), iso(7))

        # And it saves.
        self.driver.execute_script("arguments[0].requestSubmit(arguments[0].querySelector("
                                   "'button[value=save]'));", form)
        from selenium.webdriver.support.ui import WebDriverWait
        WebDriverWait(self.driver, 10).until(lambda d: "ok=added" in d.current_url)
        b = Booking.objects.get()
        self.assertEqual(b.checkout.astimezone(store.tzinfo()).date(), day(7))

    def test_edit_forms_start_checkout_after_arrival(self):
        from selenium.webdriver.common.by import By

        b = store.save("Joneses", store.lodge_time(day(20), store.default_time("arrival_time")),
                       store.lodge_time(day(24), store.default_time("checkout_time")))
        self.open_page()
        form = self.driver.find_element(By.XPATH, f"//input[@name='id'][@value='{b.id}']/..")
        checkout = self.field(form, "checkout_date")
        self.assertEqual(checkout.get_attribute("min"), iso(20))
        self.assertEqual(checkout.get_attribute("value"), iso(24))
        self.pick(self.field(form, "arrival_date"), iso(30))
        self.assertEqual(checkout.get_attribute("value"), iso(31))
