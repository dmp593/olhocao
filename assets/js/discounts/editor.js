(() => {
  const form = document.querySelector("[data-discount-form]");
  const example = document.querySelector("[data-discount-example]");
  if (!form || !example) return;

  const currency = new Intl.NumberFormat(document.documentElement.lang, {
    style: "currency",
    currency: "EUR",
  });

  function decimalUnits(value, precision) {
    const decimal = value.trim().replace(",", ".");
    if (!/^\d+(?:\.\d{0,4})?$/.test(decimal)) return null;
    const [whole, fraction = ""] = decimal.split(".");
    const digits = fraction.padEnd(precision, "0").slice(0, precision);
    return BigInt(whole + digits);
  }

  function roundedDivision(value, divisor) {
    return (value + divisor / 2n) / divisor;
  }

  const formatPrice = (cents) => currency.format(Number(cents) / 100);

  function updateExample() {
    const exampleSubtotal = 6000n;
    const minimum = decimalUnits(form.elements.minimum_eligible_amount_eur.value, 2) ?? 0n;
    const subtotal = minimum > exampleSubtotal ? minimum : exampleSubtotal;
    const configuredValue = decimalUnits(form.elements.value.value, 4);
    const isPercentage = form.elements.discount_type.value === "percentage";
    const eligibleValue = configuredValue !== null
      && configuredValue > 0n
      && (!isPercentage || configuredValue <= 1000000n);
    example.querySelector("[data-example-subtotal]").textContent = formatPrice(subtotal);

    let afterDiscount = example.dataset.emptyPrice;
    if (eligibleValue) {
      const amount = isPercentage
        ? roundedDivision(subtotal * configuredValue, 1000000n)
        : roundedDivision(configuredValue, 100n);
      afterDiscount = formatPrice(amount < subtotal ? subtotal - amount : 0n);
    }
    example.querySelector("[data-example-total]").textContent = afterDiscount;

    const channels = [...form.querySelectorAll('input[name="eligible_sale_channels"]:checked')];
    const channelSummary = example.querySelector("[data-example-channels]");
    channelSummary.textContent = channels.map((channel) => (
      channel.closest("label").querySelector("strong").textContent
    )).join(", ");
    channelSummary.hidden = channels.length === 0;
    example.querySelector("[data-subscription-example]").hidden = !channels.some(
      (channel) => channel.value === "subscription"
    );
  }

  form.addEventListener("input", updateExample);
  form.addEventListener("change", updateExample);
  updateExample();
})();
