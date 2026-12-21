(() => {
  const dialog = document.querySelector("#grid-setpoint-dialog");
  if (!dialog) return;
  const form = document.querySelector("#grid-setpoint-form");
  const input = document.querySelector("#grid-setpoint-kw");
  const apply = document.querySelector("#grid-setpoint-apply");
  const message = document.querySelector("#grid-setpoint-message");

  document.querySelector("#grid-setpoint-open").addEventListener("click", () => {
    const watts = lastLive?.grid_setpoint_w;
    input.value = Number.isFinite(watts) ? watts / 1000 : "";
    message.textContent = lastLive?.feed_in_state === "limited:0"
      ? "The current feed-in limit can prevent export." : "";
    dialog.showModal();
  });
  document.querySelector("#grid-setpoint-close").addEventListener("click", () => dialog.close());
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    apply.disabled = true;
    message.textContent = "Applying grid setpoint…";
    try {
      const response = await fetch("/api/control/grid-setpoint", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kw: input.valueAsNumber }),
      });
      const result = await response.json();
      if (!response.ok || !result.ok) throw new Error(result.error || "Setpoint request failed.");
      lastLive = { ...lastLive, ai_ess_override_enabled: true };
      updateControlButtons();
      message.textContent = `Requested ${result.watts / 1000} kW. Override is on.`;
    } catch (error) {
      message.textContent = error.message || "Setpoint request failed.";
    } finally {
      apply.disabled = false;
    }
  });
})();
