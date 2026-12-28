/* RTA device credential for the sign-in page (device lock).
 *
 * HTTPS or localhost: an ECDSA P-256 key pair whose private key is created NON-extractable and kept in this
 * browser's IndexedDB. At sign-in the page asks the server for a one-time challenge and signs it.
 * Plain HTTP (browsers disable crypto keys there): a random 256-bit secret kept in IndexedDB instead.
 * Nothing here is shared between browsers or sites; clearing site data creates a new, unapproved device.
 */
(function () {
  var DB = 'rta-device', STORE = 'cred', KEY_ID = 'key', SECRET_ID = 'secret';

  function open() {
    return new Promise(function (resolve, reject) {
      var r = indexedDB.open(DB, 1);
      r.onupgradeneeded = function () { r.result.createObjectStore(STORE); };
      r.onsuccess = function () { resolve(r.result); };
      r.onerror = function () { reject(r.error); };
    });
  }
  function get(id) {
    return open().then(function (db) {
      return new Promise(function (resolve, reject) {
        var q = db.transaction(STORE, 'readonly').objectStore(STORE).get(id);
        q.onsuccess = function () { resolve(q.result || null); };
        q.onerror = function () { reject(q.error); };
      });
    });
  }
  function put(id, value) {
    return open().then(function (db) {
      return new Promise(function (resolve, reject) {
        var t = db.transaction(STORE, 'readwrite');
        t.objectStore(STORE).put(value, id);
        t.oncomplete = function () { resolve(); };
        t.onerror = function () { reject(t.error); };
      });
    });
  }
  function b64(buf) {
    var bytes = new Uint8Array(buf), s = '';
    for (var i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s);
  }
  var strong = !!(window.isSecureContext && window.crypto && window.crypto.subtle);

  function keyPair() {
    return get(KEY_ID).then(function (k) {
      if (k) return { pair: k, isNew: false };
      return crypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, false, ['sign', 'verify'])
        .then(function (pair) { return put(KEY_ID, pair).then(function () { return { pair: pair, isNew: true }; }); });
    });
  }
  function secret() {
    return get(SECRET_ID).then(function (s) {
      if (s) return { secret: s, isNew: false };
      var bytes = new Uint8Array(32);
      crypto.getRandomValues(bytes);
      var value = b64(bytes.buffer);
      return put(SECRET_ID, value).then(function () { return { secret: value, isNew: true }; });
    });
  }

  window.RTADevice = {
    strong: strong,
    /* Is this browser already holding a device credential? (used to show the "name this device" box) */
    isNew: function () { return (strong ? keyPair() : secret()).then(function (r) { return r.isNew; }); },
    /* Fill the hidden form fields with the device proof for this username. The challenge comes from the
       sign-in page, or from the invite link itself on the join page (data-challenge on the form). */
    prove: function (form, username) {
      var challengeUrl = form.getAttribute('data-challenge') || '/login/challenge';
      if (!strong) {
        return secret().then(function (r) { form.elements.device_secret.value = r.secret; });
      }
      return keyPair().then(function (r) {
        return fetch(challengeUrl, { credentials: 'same-origin', cache: 'no-store' })
          .then(function (res) { if (!res.ok) throw new Error('challenge'); return res.json(); })
          .then(function (data) {
            var msg = new TextEncoder().encode('rta-login:' + data.nonce + ':' + username.trim().toLowerCase());
            return Promise.all([
              crypto.subtle.exportKey('spki', r.pair.publicKey),
              crypto.subtle.sign({ name: 'ECDSA', hash: 'SHA-256' }, r.pair.privateKey, msg)
            ]);
          })
          .then(function (parts) {
            form.elements.device_pub.value = b64(parts[0]);
            form.elements.device_sig.value = b64(parts[1]);
          });
      });
    }
  };

  /* Wire up the sign-in form, or the invite (join) form. */
  document.addEventListener('DOMContentLoaded', function () {
    var form = document.getElementById('login-form') || document.getElementById('join-form');
    if (!form) return;
    var optional = form.getAttribute('data-device-optional') === '1';
    var note = document.getElementById('device-note');
    if (!window.indexedDB) {
      if (note) note.textContent = 'This browser cannot store a device credential (private browsing?). Use a normal window.';
      if (!optional) return;
    }
    var isJoin = form.id === 'join-form';
    window.RTADevice.isNew().then(function () {
      if (note && !isJoin) note.textContent = strong ? 'This device signs in with a protected browser key.'
        : 'Plain HTTP address: this device signs in with a browser secret (weaker than the HTTPS address).';
    }).catch(function () {
      if (note) note.textContent = 'This browser cannot store a device credential. Allow site data and use a normal window.';
    });
    var sending = false;
    form.addEventListener('submit', function (ev) {
      if (sending) return;
      ev.preventDefault();
      var btn = form.querySelector('button[type=submit]');
      if (btn) btn.disabled = true;
      window.RTADevice.prove(form, form.elements.username.value).then(function () {
        sending = true;
        form.submit();
      }).catch(function () {
        if (optional) { sending = true; form.submit(); return; }   /* join still works; device registers at sign-in */
        if (btn) btn.disabled = false;
        if (note) note.textContent = 'This device could not prepare its sign-in proof. Reload the page and try again.';
      });
    });
  });
})();
