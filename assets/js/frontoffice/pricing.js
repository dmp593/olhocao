function revealPriceFamily() {
  const family = document.querySelector('.catalog-price-family:target');
  const navigation = document.getElementById('navbar');
  if (!family || !navigation) return;

  const group = family.getBoundingClientRect();
  const navigationBottom = navigation.getBoundingClientRect().bottom;
  const clearance = navigationBottom + 12;
  if (group.top < clearance && group.bottom > navigationBottom) {
    window.scrollBy({ top: group.top - clearance, behavior: 'instant' });
  }
}

// A fresh fragment scroll may use the header's dimensions from before text zoom.
function afterFragmentScroll() {
  requestAnimationFrame(revealPriceFamily);
}

if (document.readyState === 'complete') afterFragmentScroll();
else window.addEventListener('load', afterFragmentScroll, { once: true });
window.addEventListener('hashchange', afterFragmentScroll);
