/* Scan a folder on this PC from the browser. Files stay on the PC. */
(function () {
  const MAX_FILES = 6000;

  function gray(data, i) {
    return (data[i] + data[i + 1] + data[i + 2]) / 3;
  }

  function measure(bitmap) {
    const width = bitmap.width;
    const height = bitmap.height;
    const canvas = document.createElement("canvas");
    const ctx = canvas.getContext("2d", { willReadFrequently: true });

    canvas.width = 9;
    canvas.height = 8;
    ctx.drawImage(bitmap, 0, 0, 9, 8);
    const hashPx = ctx.getImageData(0, 0, 9, 8).data;
    let bits = 0n;
    for (let y = 0; y < 8; y++) {
      for (let x = 0; x < 8; x++) {
        const left = gray(hashPx, (y * 9 + x) * 4);
        const right = gray(hashPx, (y * 9 + x + 1) * 4);
        bits = (bits << 1n) | (left > right ? 1n : 0n);
      }
    }

    canvas.width = 16;
    canvas.height = 16;
    ctx.drawImage(bitmap, 0, 0, 16, 16);
    const thumbPx = ctx.getImageData(0, 0, 16, 16).data;
    const thumb = new Uint8ClampedArray(16 * 16 * 3);
    for (let i = 0, j = 0; i < thumbPx.length; i += 4, j += 3) {
      thumb[j] = thumbPx[i];
      thumb[j + 1] = thumbPx[i + 1];
      thumb[j + 2] = thumbPx[i + 2];
    }

    const sw = Math.min(128, width);
    const sh = Math.min(128, height);
    canvas.width = sw;
    canvas.height = sh;
    ctx.drawImage(bitmap, 0, 0, sw, sh);
    const sharpPx = ctx.getImageData(0, 0, sw, sh).data;
    let acc = 0;
    let n = 0;
    if (sw >= 4 && sh >= 4) {
      for (let y = 0; y < sh - 1; y++) {
        for (let x = 0; x < sw - 1; x++) {
          const i = (y * sw + x) * 4;
          const right = (y * sw + x + 1) * 4;
          const down = ((y + 1) * sw + x) * 4;
          acc += Math.abs(gray(sharpPx, i) - gray(sharpPx, right));
          acc += Math.abs(gray(sharpPx, i) - gray(sharpPx, down));
          n += 2;
        }
      }
    }
    return { width, height, hash: bits, thumb, sharpness: n ? acc / n : 0 };
  }

  function hamming(a, b) {
    let x = a ^ b;
    let count = 0;
    while (x) {
      count += Number(x & 1n);
      x >>= 1n;
    }
    return count;
  }

  function thumbDistance(a, b) {
    let acc = 0;
    for (let i = 0; i < a.length; i++) acc += Math.abs(a[i] - b[i]);
    return acc / a.length;
  }

  function annotate(files) {
    const best = files.reduce((top, item) =>
      item.pixels > top.pixels ||
      (item.pixels === top.pixels && item.sharpness > top.sharpness) ||
      (item.pixels === top.pixels && item.sharpness === top.sharpness && item.bpp > top.bpp) ||
      (item.pixels === top.pixels && item.sharpness === top.sharpness && item.bpp === top.bpp && item.size > top.size)
        ? item
        : top
    );
    const others = files.filter((item) => item !== best);
    for (const item of files) {
      if (item === best) {
        const bits = [];
        if (others.some((o) => o.pixels < item.pixels * 0.85)) bits.push("höchste Auflösung");
        if (others.some((o) => o.sharpness + 1.5 < item.sharpness)) bits.push("am schärfsten");
        if (others.some((o) => o.bpp < item.bpp * 0.75)) bits.push("weniger komprimiert");
        if (!bits.length && others.some((o) => o.size < item.size)) bits.push("grössere Datei");
        item.suggest_delete = false;
        item.reason = "Vorschlag: behalten" + (bits.length ? " — " + bits.join(", ") : "");
      } else {
        const bits = [];
        if (item.pixels < best.pixels * 0.85) {
          bits.push(`nur ${item.width}×${item.height} statt ${best.width}×${best.height}`);
        }
        if (item.sharpness + 1.5 < best.sharpness) bits.push("unschärfer");
        if (item.bpp < best.bpp * 0.75) bits.push("stärker komprimiert");
        if (!bits.length && item.size < best.size) bits.push("kleinere Datei bei gleichem Motiv");
        if (!bits.length) bits.push("geringfügig schwächer");
        item.suggest_delete = true;
        item.reason = "Vorschlag löschen: " + bits.join(", ");
      }
    }
  }

  function cluster(items, threshold) {
    const colorLimit = 12 + threshold * 1.6;
    const parent = items.map((_, i) => i);
    const find = (i) => {
      while (parent[i] !== i) {
        parent[i] = parent[parent[i]];
        i = parent[i];
      }
      return i;
    };
    const union = (a, b) => {
      const ra = find(a);
      const rb = find(b);
      if (ra !== rb) parent[rb] = ra;
    };
    for (let i = 0; i < items.length; i++) {
      for (let j = i + 1; j < items.length; j++) {
        if (Math.abs(items[i].aspect - items[j].aspect) > 0.12) continue;
        if (hamming(items[i].hash, items[j].hash) > threshold) continue;
        if (thumbDistance(items[i].thumb, items[j].thumb) > colorLimit) continue;
        union(i, j);
      }
    }
    const groups = new Map();
    items.forEach((item, i) => {
      const root = find(i);
      if (!groups.has(root)) groups.set(root, []);
      groups.get(root).push(item);
    });
    return [...groups.values()].filter((group) => group.length >= 2);
  }

  async function walk(dir, prefix, recursive, files) {
    for await (const [name, handle] of dir.entries()) {
      if (name.startsWith(".")) continue;
      const rel = prefix ? `${prefix}/${name}` : name;
      if (handle.kind === "file") {
        if (!/\.jpe?g$/i.test(name)) continue;
        files.push({ handle, parent: dir, name, path: rel });
        if (files.length > MAX_FILES) {
          throw new Error(`Mehr als ${MAX_FILES} Fotos. Bitte einen kleineren Ordner wählen.`);
        }
      } else if (handle.kind === "directory" && recursive) {
        await walk(handle, rel, true, files);
      }
    }
  }

  async function scanHandle(dirHandle, options) {
    const recursive = options.recursive !== false;
    const threshold = Math.max(0, Math.min(24, Number(options.threshold) || 10));
    const onProgress = options.onProgress || function () {};
    const files = [];
    await walk(dirHandle, dirHandle.name, recursive, files);
    const items = [];
    let errors = 0;
    for (let i = 0; i < files.length; i++) {
      const entry = files[i];
      onProgress(i + 1, files.length, entry.name);
      try {
        const file = await entry.handle.getFile();
        const bitmap = await createImageBitmap(file);
        const measured = measure(bitmap);
        bitmap.close();
        if (measured.width < 8 || measured.height < 8) continue;
        const pixels = measured.width * measured.height;
        items.push({
          path: entry.path,
          name: entry.name,
          width: measured.width,
          height: measured.height,
          pixels,
          size: file.size,
          sharpness: Math.round(measured.sharpness * 100) / 100,
          bpp: Math.round((file.size / pixels) * 1000) / 1000,
          aspect: measured.width / measured.height,
          hash: measured.hash,
          thumb: measured.thumb,
          previewUrl: URL.createObjectURL(file),
          parent: entry.parent,
          fileName: entry.name,
        });
      } catch (err) {
        errors += 1;
      }
    }
    const raw = cluster(items, threshold);
    const sets = raw.map((group) => {
      annotate(group);
      let distance = 0;
      for (let a = 0; a < group.length; a++) {
        for (let b = a + 1; b < group.length; b++) {
          distance = Math.max(distance, hamming(group[a].hash, group[b].hash));
        }
      }
      const spread = Math.max(...group.map((f) => f.pixels)) / Math.max(1, Math.min(...group.map((f) => f.pixels)));
      group.sort((a, b) => Number(a.suggest_delete) - Number(b.suggest_delete) || b.pixels - a.pixels);
      return {
        count: group.length,
        distance,
        spread,
        files: group.map((item) => ({
          path: item.path,
          name: item.name,
          width: item.width,
          height: item.height,
          size: item.size,
          sharpness: item.sharpness,
          bpp: item.bpp,
          suggest_delete: item.suggest_delete,
          reason: item.reason,
          previewUrl: item.previewUrl,
          parent: item.parent,
          fileName: item.fileName,
        })),
      };
    });
    sets.sort((a, b) => b.spread - a.spread || b.count - a.count || a.distance - b.distance);
    sets.forEach((set, index) => {
      set.id = index + 1;
    });
    return { ok: true, scanned: files.length, groups: sets.length, sets, error_count: errors };
  }

  window.LocalDup = {
    bridge: "http://127.0.0.1:8792",
    scanHandle,
    async ping() {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 800);
      try {
        const res = await fetch(this.bridge + "/health", { signal: ctrl.signal });
        if (!res.ok) return false;
        const data = await res.json();
        return !!data.ok;
      } catch (err) {
        return false;
      } finally {
        clearTimeout(timer);
      }
    },
  };
})();
