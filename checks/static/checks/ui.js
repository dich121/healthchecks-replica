const toast = document.querySelector(".toast");
let toastTimer;
document.addEventListener("click", async event => {
    const button = event.target.closest("[data-copy]");
    if (!button) return;
    const url = new URL(button.dataset.copy, location.origin).href;
    try {
        await navigator.clipboard.writeText(url);
        toast.textContent = "已复制心跳地址";
        toast.hidden = false;
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => toast.hidden = true, 2000);
    } catch {
        window.prompt("请复制心跳地址", url);
    }
});

const menus = document.querySelectorAll(".tools details");
document.addEventListener("click", event => {
    menus.forEach(menu => {
        if (!menu.contains(event.target)) menu.open = false;
    });
});
document.addEventListener("keydown", event => {
    if (event.key === "Escape") menus.forEach(menu => menu.open = false);
});

const cron = document.querySelector("#id_cron");
if (cron) {
    const period = document.querySelector("#id_period");
    function updatePeriod() {
        period.disabled = Boolean(cron.value.trim());
        period.closest(".field").hidden = period.disabled;
    }
    cron.addEventListener("input", updatePeriod);
    updatePeriod();
}

const kind = document.querySelector("#id_kind");
if (kind) {
    function updateFields() {
        for (const name of ["email", "webhook", "signing_secret"]) {
            const field = document.querySelector('[data-field="' + name + '"]');
            field.hidden = name !== kind.value;
            field.querySelector("input").disabled = field.hidden;
        }
    }
    kind.addEventListener("change", updateFields);
    updateFields();
}

function drawChart(canvas, points) {
    const ctx = canvas.getContext("2d");
    const tooltip = canvas.nextElementSibling;
    const left = 34;
    let selected = -1;
    let spacing;

    function paint() {
        const ceiling = Math.max(4, Math.ceil(Math.max(...points.map(p => p.count)) / 4) * 4);
        const width = canvas.clientWidth;
        const height = canvas.clientHeight;
        const scale = window.devicePixelRatio || 1;
        canvas.width = width * scale;
        canvas.height = height * scale;
        ctx.scale(scale, scale);
        const bottom = height - 28;
        const right = width - 20;
        spacing = (right - left) / (points.length - 1);
        const x = i => left + i * spacing;
        const y = value => bottom - (bottom - 12) * value / ceiling;
        ctx.font = '12px "Segoe UI", sans-serif';
        ctx.fillStyle = "#73828d";
        ctx.textAlign = "right";
        ctx.strokeStyle = "#dfe6e8";
        ctx.setLineDash([3, 4]);
        for (let row = 0; row <= 4; row++) {
            const tick = row * ceiling / 4;
            ctx.fillText(tick, left - 12, y(tick) + 4);
            ctx.beginPath();
            ctx.moveTo(left, y(tick));
            ctx.lineTo(right, y(tick));
            ctx.stroke();
        }
        ctx.textAlign = "center";
        const labels = width < 460 ? 4 : 7;
        for (let index = 0; index < labels; index++) {
            const i = Math.round(index * (points.length - 1) / (labels - 1));
            ctx.fillText(points[i].label, x(i), height - 4);
        }
        ctx.setLineDash([]);
        const curve = new Path2D();
        curve.moveTo(left, y(points[0].count));
        for (let i = 1; i < points.length; i++) {
            const middle = x(i - 0.5);
            curve.bezierCurveTo(middle, y(points[i-1].count), middle, y(points[i].count), x(i), y(points[i].count));
        }
        ctx.lineWidth = 2.5;
        ctx.strokeStyle = "#059979";
        ctx.stroke(curve);
        curve.lineTo(right, bottom);
        curve.lineTo(left, bottom);
        const fill = ctx.createLinearGradient(0, 0, 0, bottom);
        fill.addColorStop(0, "#10b98450");
        fill.addColorStop(1, "#10b98408");
        ctx.fillStyle = fill;
        ctx.fill(curve);
        points.forEach((point, i) => {
            if (i !== selected && !point.count) return;
            ctx.beginPath();
            ctx.arc(x(i), y(point.count), i === selected ? 5 : 3.5, 0, Math.PI * 2);
            ctx.fillStyle = "white";
            ctx.fill();
            ctx.stroke();
        });
        tooltip.hidden = selected < 0;
        if (selected >= 0) {
            const point = points[selected];
            tooltip.textContent = point.label + " · " + point.count + " 次";
            tooltip.style.left = Math.max(0, Math.min(x(selected) - 44, width - tooltip.offsetWidth)) + "px";
        }
    }

    canvas.addEventListener("pointermove", event => {
        selected = Math.max(0, Math.min(points.length - 1, Math.round((event.offsetX - left) / spacing)));
        paint();
    });
    canvas.addEventListener("pointerleave", () => {
        selected = -1;
        paint();
    });
    new ResizeObserver(paint).observe(canvas);
    return updated => {
        points = updated;
        paint();
    };
}

async function refreshPage(updateChart) {
    if (document.hidden || document.querySelector(".tools details[open]")) return;
    const refresh = document.querySelector(".refresh");
    try {
        const response = await fetch(location.href, {
            headers: {"X-Dashboard-Refresh": "1"},
            cache: "no-store",
            signal: AbortSignal.timeout(10000)
        });
        if (response.redirected) {
            location.reload();
            return;
        }
        if (!response.ok) throw new Error("刷新失败");
        const snapshot = new DOMParser().parseFromString(await response.text(), "text/html");
        for (const block of document.querySelectorAll("[data-live]")) {
            const next = snapshot.querySelector('[data-live="' + block.dataset.live + '"]');
            if (!next || block.isEqualNode(next)) continue;
            for (const notice of block.querySelectorAll("details[open]")) {
                const replacement = next.querySelector("#" + notice.id);
                if (replacement) replacement.open = true;
            }
            const focused = block.contains(document.activeElement) ? document.activeElement : null;
            const noticeId = focused?.closest("details")?.id;
            const scroll = block.scrollTop;
            block.replaceChildren(...next.childNodes);
            block.scrollTop = scroll;
            if (noticeId) document.getElementById(noticeId)?.querySelector("summary")?.focus({preventScroll:true});
        }
        if (updateChart) updateChart(JSON.parse(snapshot.querySelector("#points").textContent));
        refresh.querySelector("span").textContent = snapshot.querySelector(".refresh span").textContent;
        refresh.classList.remove("error");
        refresh.title = "每 15 秒自动更新，点击立即刷新";
    } catch {
        refresh.classList.add("error");
        refresh.title = "更新失败，点击重试";
        refresh.querySelector("span").textContent = "更新失败";
    }
}

if (document.querySelector(".refresh")) {
    const canvas = document.querySelector(".plot canvas");
    const updateChart = canvas && drawChart(canvas, JSON.parse(document.getElementById("points").textContent));
    setInterval(() => refreshPage(updateChart), 15000);
}
