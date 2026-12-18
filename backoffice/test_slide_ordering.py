from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from frontoffice.models import HomeSlide, HomeSlideKind


class HomeSlideOrderingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.editor = users.create_user(username="slide-editor", is_staff=True)
        cls.other_editor = users.create_user(username="other-slide-editor", is_staff=True)
        cls.customer = users.create_user(username="slide-customer")
        cls.list_url = reverse("backoffice:site_content_collection", args=("slides",))
        cls.hero_url = reverse("backoffice:home_slide_order", args=(HomeSlideKind.HERO,))
        cls.benefits_url = reverse("backoffice:home_slide_order", args=(HomeSlideKind.BENEFIT,))
        cls.hidden = HomeSlide.objects.create(
            kind=HomeSlideKind.HERO, title_en="Unpublished slide", is_active=False, order=1000
        )

    def setUp(self):
        self.client.force_login(self.editor)

    def group(self, kind, client=None):
        response = (client or self.client).get(self.list_url)
        return next(group for group in response.context["slide_carousels"] if group["kind"] == kind)

    def post_order(self, payload, url=None, client=None):
        return (client or self.client).post(
            url or self.hero_url, payload, content_type="application/json"
        )

    def test_staff_reorders_one_group_and_publication_preserves_visibility(self):
        group = self.group(HomeSlideKind.HERO)
        benefits = self.group(HomeSlideKind.BENEFIT)
        entries = list(reversed(group["entries"]))
        ids = [slide.pk for slide in entries]

        response = self.post_order({"slide_ids": ids, "revision": group["revision"]})

        self.assertEqual(response.status_code, 200)
        saved = self.group(HomeSlideKind.HERO)
        self.assertEqual([slide.pk for slide in saved["entries"]], ids)
        self.assertEqual(response.json()["revision"], saved["revision"])
        self.assertEqual(self.group(HomeSlideKind.BENEFIT)["revision"], benefits["revision"])
        for position, (slide, previous) in enumerate(
            zip(saved["entries"], entries, strict=True), start=1
        ):
            self.assertEqual(slide.order, position)
            if slide.order != previous.order:
                self.assertEqual(slide.updated_by, self.editor)
                self.assertGreater(slide.updated_at, previous.updated_at)
            self.assertEqual(slide.is_active, previous.is_active)
        landing = self.client.get(reverse("frontoffice:home"))
        self.assertEqual(
            [slide.pk for slide in landing.context["home_slides"]],
            [slide.pk for slide in entries if slide.is_active],
        )

    def test_bad_ids_are_rejected_without_writing(self):
        hero = self.group(HomeSlideKind.HERO)
        benefits = self.group(HomeSlideKind.BENEFIT)
        ids = [slide.pk for slide in hero["entries"]]
        for invalid in (
            ids[:-1],
            [True, *ids[1:]],
            [str(ids[0]), *ids[1:]],
            [ids[1], *ids[1:]],
            [benefits["entries"][0].pk, *ids[1:]],
            [max(ids) + 999, *ids[1:]],
        ):
            with self.subTest(ids=invalid):
                self.assertEqual(
                    self.post_order(
                        {"slide_ids": invalid, "revision": hero["revision"]}
                    ).status_code,
                    400,
                )
        self.assertEqual(self.post_order({"slide_ids": ids, "revision": None}).status_code, 400)
        self.assertEqual(
            self.post_order(
                {"slide_ids": ids, "revision": hero["revision"]},
                url=reverse("backoffice:home_slide_order", args=("services",)),
            ).status_code,
            404,
        )
        self.assertEqual(self.group(HomeSlideKind.HERO)["revision"], hero["revision"])
        self.assertEqual(self.group(HomeSlideKind.BENEFIT)["revision"], benefits["revision"])

    def test_two_editors_cannot_overwrite_changes_from_the_same_snapshot(self):
        second = Client()
        second.force_login(self.other_editor)
        hero = self.group(HomeSlideKind.HERO)
        revision = self.group(HomeSlideKind.HERO, second)["revision"]
        ids = [slide.pk for slide in hero["entries"]]
        self.assertEqual(
            self.post_order({"slide_ids": ids[::-1], "revision": revision}).status_code, 200
        )
        self.assertEqual(
            self.post_order({"slide_ids": ids, "revision": revision}, client=second).status_code,
            409,
        )
        self.assertEqual(
            [slide.pk for slide in self.group(HomeSlideKind.HERO)["entries"]], ids[::-1]
        )

    def test_manual_position_obeys_the_same_sequence_and_rejects_stale_form(self):
        create = self.client.get(reverse("backoffice:site_content_create", args=("slides",)))
        self.assertEqual(create.context["form"]["order"].value(), 1)
        hero = self.group(HomeSlideKind.HERO)
        slide = hero["entries"][0]
        url = reverse("backoffice:site_content_edit", args=("slides", slide.pk))
        editor = self.client.get(url)
        self.assertEqual(editor.context["form"]["order"].value(), 1)
        payload = {
            name: getattr(slide, name)
            for name in (
                "kind",
                "title_pt",
                "title_en",
                "description_pt",
                "description_en",
                "image_alt_pt",
                "image_alt_en",
                "cta_text_pt",
                "cta_text_en",
                "cta_destination",
                "is_active",
            )
        }
        payload.update(order=3, slide_revision=editor.context["slide_revision"])
        self.assertRedirects(self.client.post(url, payload), self.list_url)
        entries = self.group(HomeSlideKind.HERO)["entries"]
        self.assertEqual(entries[2].pk, slide.pk)
        self.assertEqual([entry.order for entry in entries], list(range(1, len(entries) + 1)))
        self.assertEqual(self.client.post(url, payload).status_code, 409)

    def test_reorder_is_staff_only_and_csrf_protected(self):
        hero = self.group(HomeSlideKind.HERO)
        payload = {
            "slide_ids": [slide.pk for slide in hero["entries"]],
            "revision": hero["revision"],
        }
        self.assertEqual(self.client.get(self.hero_url).status_code, 405)
        anon = Client()
        self.assertEqual(self.post_order(payload, client=anon).status_code, 302)
        anon.force_login(self.customer)
        self.assertEqual(self.post_order(payload, client=anon).status_code, 403)
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.editor)
        self.assertEqual(self.post_order(payload, client=protected).status_code, 403)
        token = protected.get(self.list_url).cookies["csrftoken"].value
        self.assertEqual(
            protected.post(
                self.hero_url, payload, content_type="application/json", HTTP_X_CSRFTOKEN=token
            ).status_code,
            200,
        )
