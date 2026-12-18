#!/usr/bin/env bash
set -euo pipefail

unset EXPECT_RICH_DEMO EXPECT_CATALOG_DEMO EXPECT_HOTEL_PHOTOS
unset EXPECT_CAPACITY_FIXTURE EXPECT_EMPTY_STAY_FIXTURE

E2E_BROWSER_FIXTURE=daily EXPECT_RICH_DEMO=1 EXPECT_CATALOG_DEMO=1 EXPECT_HOTEL_PHOTOS=3 \
  playwright test --workers=2 \
    activity_purchase_terms.spec.js activity_schedule.spec.js enlarged_secondary_pages.spec.js \
    first_dog_activity.spec.js first_dog_hotel.spec.js hotel_capacity_step.spec.js \
    hotel_gallery.spec.js hotel_public_cards.spec.js public_activity_catalog.spec.js stay_media.spec.js \
    --grep-invert '@capacity|@empty'

E2E_BROWSER_FIXTURE=capacity EXPECT_CAPACITY_FIXTURE=1 \
  playwright test hotel_capacity_step.spec.js --grep '@capacity'

E2E_BROWSER_FIXTURE=empty EXPECT_EMPTY_STAY_FIXTURE=1 \
  playwright test hotel_capacity_step.spec.js --grep '@empty'
