/* CivicSense web reporting: sign in (phone OTP) → terms → report → done.
   Server endpoints live in landing/civic_web.py and use the app's own rules. */
(function () {
  'use strict';

  var app = document.getElementById('crApp');
  if (!app) return;
  var d = app.dataset;
  var MAX_PHOTOS = parseInt(d.maxPhotos, 10) || 3;
  var MAX_EDGE = 1600; // px; photos are resized before upload to save data

  var $ = function (id) { return document.getElementById(id); };
  var steps = { signIn: $('crSignIn'), terms: $('crTerms'), form: $('crForm'), done: $('crDone') };

  var state = {
    signedIn: d.signedIn === '1',
    terms: d.terms === '1',
    phone: '',
    requestId: newRequestId(),
    photos: [], // {key, id|null, url, status: 'uploading'|'ok'|'error'}
    location: null
  };

  // ── helpers ──────────────────────────────────────────────────────────────
  function newRequestId() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    var s = '';
    for (var i = 0; i < 32; i++) s += Math.floor(Math.random() * 16).toString(16);
    return s;
  }

  function csrf() {
    var m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : '';
  }

  function request(url, opts) {
    opts = opts || {};
    var headers = { 'X-CSRFToken': csrf(), 'X-Requested-With': 'XMLHttpRequest' };
    var body = opts.body;
    if (body && !(body instanceof FormData)) {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(body);
    }
    return fetch(url, { method: opts.method || 'POST', headers: headers, body: body, credentials: 'same-origin' })
      .then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (data) {
          if (res.status === 401) { onSignedOut(); }
          if (!res.ok || data.ok === false) {
            var err = new Error(data.message || 'Something went wrong. Please try again.');
            err.status = res.status;
            throw err;
          }
          return data;
        });
      }, function () {
        throw new Error('No connection. Check your internet and try again.');
      });
  }

  function busy(btn, on, label) {
    if (!btn) return;
    btn.disabled = !!on;
    btn.classList.toggle('is-busy', !!on);
    var span = btn.querySelector('span');
    if (span) {
      if (on) { btn.dataset.label = span.textContent; span.textContent = label || 'Please wait…'; }
      else if (btn.dataset.label) { span.textContent = btn.dataset.label; }
    }
  }

  function setError(id, msg) { var el = $(id); if (el) el.textContent = msg || ''; }

  function show(name) {
    Object.keys(steps).forEach(function (k) { steps[k].hidden = k !== name; });
    $('crAccount').hidden = !state.signedIn;
    var first = steps[name].querySelector('input:not([type=hidden]):not([type=file]), button');
    window.scrollTo({ top: 0, behavior: 'smooth' });
    if (name !== 'form' && first) setTimeout(function () { first.focus({ preventScroll: true }); }, 250);
  }

  function route() {
    if (!state.signedIn) return show('signIn');
    if (!state.terms) return show('terms');
    if (d.next === 'my-reports') { window.location.href = d.urlMy; return; }
    show('form');
  }

  function onSignedOut() {
    state.signedIn = false;
    state.terms = false;
    route();
  }

  // ── sign in ──────────────────────────────────────────────────────────────
  var phoneInput = $('crPhone');
  var codeInput = $('crCode');

  phoneInput.addEventListener('input', function () {
    this.value = this.value.replace(/\D/g, '').slice(0, 10);
  });
  codeInput.addEventListener('input', function () {
    this.value = this.value.replace(/\D/g, '').slice(0, 8);
    if (this.value.length >= 4) setError('crSignInError', '');
  });

  function sendCode(resend) {
    var phone = phoneInput.value.replace(/\D/g, '');
    if (!/^[6-9]\d{9}$/.test(phone)) {
      setError('crSignInError', 'Enter a valid 10-digit mobile number.');
      phoneInput.focus();
      return;
    }
    setError('crSignInError', '');
    var btn = resend ? $('crResend') : $('crSendBtn');
    busy(btn, true, 'Sending…');
    request(resend ? d.urlResend : d.urlSend, { body: { phone: phone } })
      .then(function () {
        state.phone = phone;
        $('crCodeTo').textContent = '+91 ' + phone;
        $('crPhoneRow').hidden = true;
        $('crCodeRow').hidden = false;
        codeInput.value = '';
        codeInput.focus();
      })
      .catch(function (e) { setError('crSignInError', e.message); })
      .then(function () { busy(btn, false); });
  }

  steps.signIn.addEventListener('submit', function (e) {
    e.preventDefault();
    if ($('crCodeRow').hidden) sendCode(false); else verifyCode();
  });
  $('crResend').addEventListener('click', function () { sendCode(true); });
  $('crChangeNumber').addEventListener('click', function () {
    $('crCodeRow').hidden = true;
    $('crPhoneRow').hidden = false;
    setError('crSignInError', '');
    phoneInput.focus();
  });

  function verifyCode() {
    var code = codeInput.value.replace(/\D/g, '');
    if (code.length < 4) { setError('crSignInError', 'Enter the code from the SMS.'); return; }
    var btn = $('crVerifyBtn');
    busy(btn, true, 'Checking…');
    request(d.urlVerify, { body: { phone: state.phone, otp: code } })
      .then(function (res) {
        state.signedIn = true;
        state.terms = !!res.termsAccepted;
        var so = $('crSignOut');
        if (so && res.phoneLast4) so.textContent = 'Sign out ••' + res.phoneLast4;
        route();
      })
      .catch(function (e) { setError('crSignInError', e.message); })
      .then(function () { busy(btn, false); });
  }
  $('crVerifyBtn').addEventListener('click', verifyCode);

  $('crSignOut').addEventListener('click', function () {
    request(d.urlSignout).catch(function () {}).then(function () {
      state.signedIn = false;
      state.terms = false;
      $('crCodeRow').hidden = true;
      $('crPhoneRow').hidden = false;
      phoneInput.value = '';
      route();
    });
  });

  // ── terms ────────────────────────────────────────────────────────────────
  $('crTermsCheck').addEventListener('change', function () { $('crTermsBtn').disabled = !this.checked; });
  steps.terms.addEventListener('submit', function (e) {
    e.preventDefault();
    if (!$('crTermsCheck').checked) return;
    var btn = $('crTermsBtn');
    busy(btn, true);
    request(d.urlTerms)
      .then(function () { state.terms = true; route(); })
      .catch(function (err) { setError('crTermsError', err.message); })
      .then(function () { busy(btn, false); });
  });

  // ── photos (camera or gallery, each stamped with date and time) ─────────
  var cameraInput = $('crCameraInput');
  var galleryInput = $('crGalleryInput');
  var photoBox = $('crPhotos');
  var addRow = $('crAddRow');

  var IST = { timeZone: 'Asia/Kolkata' };
  function formatIst(date) {
    try {
      return new Intl.DateTimeFormat('en-IN', Object.assign({
        day: '2-digit', month: 'short', year: 'numeric', hour: 'numeric', minute: '2-digit', hour12: true
      }, IST)).format(date) + ' IST';
    } catch (e) { return date.toString(); }
  }

  // "Taken" time from the photo's EXIF (DateTimeOriginal, camera's own clock). null if absent.
  function readExifTaken(file) {
    if (!/jpe?g$/i.test(file.type.split('/')[1] || '') || !file.slice) return Promise.resolve(null);
    return file.slice(0, 256 * 1024).arrayBuffer().then(function (buf) {
      var v = new DataView(buf);
      if (v.byteLength < 4 || v.getUint16(0) !== 0xFFD8) return null;
      var off = 2;
      while (off + 4 < v.byteLength) {
        var marker = v.getUint16(off);
        var size = v.getUint16(off + 2);
        if (marker === 0xFFE1 && v.getUint32(off + 4) === 0x45786966) { // "Exif"
          var tiff = off + 10;
          var le = v.getUint16(tiff) === 0x4949;
          var u16 = function (o) { return v.getUint16(o, le); };
          var u32 = function (o) { return v.getUint32(o, le); };
          var findTag = function (ifd, tag) {
            var n = u16(ifd);
            for (var i = 0; i < n; i++) {
              var e = ifd + 2 + i * 12;
              if (u16(e) === tag) return e;
            }
            return -1;
          };
          var exifPtr = findTag(tiff + u32(tiff + 4), 0x8769);
          if (exifPtr < 0) return null;
          var dto = findTag(tiff + u32(exifPtr + 8), 0x9003);
          if (dto < 0) return null;
          var at = tiff + u32(dto + 8), str = '';
          for (var j = 0; j < 19 && at + j < v.byteLength; j++) str += String.fromCharCode(v.getUint8(at + j));
          var m = str.match(/^(\d{4}):(\d{2}):(\d{2}) (\d{2}):(\d{2})/);
          if (!m) return null;
          // Camera clock, no zone: show it as written.
          var months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
          var h = +m[4], ampm = h >= 12 ? 'pm' : 'am';
          h = h % 12 || 12;
          return m[3] + ' ' + months[+m[2] - 1] + ' ' + m[1] + ', ' + h + ':' + m[5] + ' ' + ampm;
        }
        if ((marker & 0xFF00) !== 0xFF00) break;
        off += 2 + size;
      }
      return null;
    }).catch(function () { return null; });
  }

  // Draw the photo (max MAX_EDGE px) with a stamp band at the bottom; returns a JPEG File.
  // Falls back to the original file, unstamped, if the browser can't decode it (e.g. HEIC on Chrome).
  function stampPhoto(file, line1) {
    return new Promise(function (resolve) {
      if (!window.createImageBitmap) return resolve({ file: file, stamped: false });
      createImageBitmap(file).then(function (bmp) {
        var scale = Math.min(1, MAX_EDGE / Math.max(bmp.width, bmp.height));
        var w = Math.round(bmp.width * scale), h = Math.round(bmp.height * scale);
        var c = document.createElement('canvas');
        c.width = w; c.height = h;
        var g = c.getContext('2d');
        g.drawImage(bmp, 0, 0, w, h);

        var fs = Math.max(14, Math.round(Math.min(w, h) * 0.034));
        var pad = Math.round(fs * 0.6);
        var line2 = 'SudoTag CivicSense' + (state.location
          ? ' · ' + state.location.lat.toFixed(5) + ', ' + state.location.lng.toFixed(5) : '');
        var band = fs * 2 + pad * 3;
        g.fillStyle = 'rgba(0,0,0,0.55)';
        g.fillRect(0, h - band, w, band);
        g.fillStyle = '#fff';
        g.textBaseline = 'top';
        g.font = '600 ' + fs + 'px system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';
        g.fillText(line1, pad, h - band + pad, w - pad * 2);
        g.font = '500 ' + Math.round(fs * 0.85) + 'px system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';
        g.fillStyle = '#FFB547';
        g.fillText(line2, pad, h - band + pad * 2 + fs, w - pad * 2);

        c.toBlob(function (blob) {
          if (!blob) return resolve({ file: file, stamped: false });
          resolve({ file: new File([blob], 'photo.jpg', { type: 'image/jpeg' }), stamped: true });
        }, 'image/jpeg', 0.85);
      }, function () { resolve({ file: file, stamped: false }); });
    });
  }

  function renderPhotos() {
    photoBox.innerHTML = '';
    state.photos.forEach(function (p) {
      var tile = document.createElement('div');
      tile.className = 'st-civic-photo is-' + p.status;
      var img = document.createElement('img');
      img.src = p.url; img.alt = 'Your photo';
      tile.appendChild(img);
      var badge = document.createElement('span');
      badge.className = 'st-civic-photo__state';
      badge.textContent = p.status === 'uploading' ? 'Uploading…'
        : p.status === 'error' ? (p.error || 'Failed')
        : p.stamped === false ? 'No time stamp' : '';
      tile.appendChild(badge);
      var rm = document.createElement('button');
      rm.type = 'button';
      rm.className = 'st-civic-photo__rm';
      rm.setAttribute('aria-label', 'Remove photo');
      rm.innerHTML = '<i class="bi bi-x-lg" aria-hidden="true"></i>';
      rm.addEventListener('click', function () {
        state.photos = state.photos.filter(function (x) { return x !== p; });
        URL.revokeObjectURL(p.url);
        renderPhotos();
      });
      tile.appendChild(rm);
      photoBox.appendChild(tile);
    });
    photoBox.hidden = !state.photos.length;
    addRow.hidden = state.photos.length >= MAX_PHOTOS;
  }

  function uploadPhoto(p, file) {
    var fd = new FormData();
    fd.append('file', file, file.name || 'photo.jpg');
    fd.append('requestId', state.requestId);
    return request(d.urlPhoto, { body: fd })
      .then(function (res) { p.id = res.id; p.status = 'ok'; })
      .catch(function (e) { p.status = 'error'; p.error = e.message; })
      .then(renderPhotos);
  }

  function addPhotos(files, fromCamera) {
    var room = MAX_PHOTOS - state.photos.length;
    if (files.length > room) setError('crFormError', 'You can add up to ' + MAX_PHOTOS + ' photos.');
    files.slice(0, room).forEach(function (file) {
      var addedAt = new Date();
      var p = { id: null, url: URL.createObjectURL(file), status: 'uploading', stamped: null };
      state.photos.push(p);
      renderPhotos();
      // Camera: the time it was taken is now. Gallery: the photo's own time, or say it was only added now.
      var label = fromCamera ? Promise.resolve('Taken ' + formatIst(addedAt))
        : readExifTaken(file).then(function (taken) {
          return taken ? 'Taken ' + taken : 'Added ' + formatIst(addedAt);
        });
      label.then(function (line1) { return stampPhoto(file, line1); }).then(function (out) {
        p.stamped = out.stamped;
        if (out.stamped) {
          URL.revokeObjectURL(p.url);
          p.url = URL.createObjectURL(out.file); // preview shows the stamp
        }
        return uploadPhoto(p, out.file);
      });
    });
  }

  cameraInput.addEventListener('change', function () {
    var files = Array.prototype.slice.call(this.files || []);
    this.value = '';
    addPhotos(files, true);
  });
  galleryInput.addEventListener('change', function () {
    var files = Array.prototype.slice.call(this.files || []);
    this.value = '';
    addPhotos(files, false);
  });

  // ── location ─────────────────────────────────────────────────────────────
  var locBtn = $('crLocateBtn');
  var locOut = $('crLocation');

  locBtn.addEventListener('click', function () {
    if (!navigator.geolocation) {
      setError('crFormError', 'This browser can’t share location. Try your phone’s browser.');
      return;
    }
    busy(locBtn, true, 'Finding you…');
    navigator.geolocation.getCurrentPosition(function (pos) {
      busy(locBtn, false);
      state.location = {
        lat: +pos.coords.latitude.toFixed(6),
        lng: +pos.coords.longitude.toFixed(6),
        accuracyM: Math.round(pos.coords.accuracy || 0)
      };
      var q = state.location.lat + ',' + state.location.lng;
      locOut.hidden = false;
      locOut.innerHTML = '<i class="bi bi-check-circle-fill" aria-hidden="true"></i> Location added' +
        (state.location.accuracyM ? ' (within ' + state.location.accuracyM + ' m)' : '') +
        ' · <a target="_blank" rel="noopener" href="https://www.google.com/maps?q=' + q + '">Check on map</a>';
      locBtn.querySelector('span').textContent = 'Update location';
      setError('crFormError', '');
    }, function (err) {
      busy(locBtn, false);
      setError('crFormError', err.code === 1
        ? 'Location is blocked. Allow location for sudotag.com in your browser settings, then try again.'
        : 'Couldn’t get your location. Move to open sky and try again.');
    }, { enableHighAccuracy: true, timeout: 20000, maximumAge: 30000 });
  });

  // ── submit ───────────────────────────────────────────────────────────────
  $('crPlate').addEventListener('input', function () {
    this.value = this.value.toUpperCase().replace(/[^A-Z0-9 ]/g, '');
  });

  steps.form.addEventListener('submit', function (e) {
    e.preventDefault();
    var cat = steps.form.querySelector('input[name=category]:checked');
    var ids = state.photos.filter(function (p) { return p.status === 'ok'; }).map(function (p) { return p.id; });
    var pending = state.photos.some(function (p) { return p.status === 'uploading'; });
    var err = !cat ? 'Choose what kind of problem this is.'
      : pending ? 'Wait for your photos to finish uploading.'
      : !ids.length ? 'Add at least one photo.'
      : !state.location ? 'Add the location: tap “Use my current location”.'
      : '';
    if (err) { setError('crFormError', err); return; }
    setError('crFormError', '');

    var btn = $('crSubmit');
    busy(btn, true, 'Sending…');
    request(d.urlReport, {
      body: {
        clientRequestId: state.requestId,
        category: cat.value,
        location: state.location,
        evidenceIds: ids,
        vehicleNumber: $('crPlate').value.trim() || null,
        description: $('crDesc').value.trim() || null,
        address: $('crAddress').value.trim() || null,
        landmark: $('crLandmark').value.trim() || null,
        termsVersion: d.termsVersion
      }
    }).then(function (res) {
      $('crDoneId').textContent = res.reportId || '';
      show('done');
    }).catch(function (e2) {
      setError('crFormError', e2.message);
    }).then(function () { busy(btn, false); });
  });

  $('crAnother').addEventListener('click', function () {
    state.photos.forEach(function (p) { URL.revokeObjectURL(p.url); });
    state.photos = [];
    state.location = null;
    state.requestId = newRequestId();
    steps.form.reset();
    locOut.hidden = true;
    locBtn.querySelector('span').textContent = 'Use my current location';
    renderPhotos();
    show('form');
  });

  route();
})();
