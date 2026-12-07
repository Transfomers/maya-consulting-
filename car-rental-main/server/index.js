const express = require("express");
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const {
  sendVerificationOtpEmail,
  sendPasswordResetOtpEmail,
  sendPasswordChangedEmail,
} = require("./emailService");

const app = express();
const PORT = process.env.PORT || 5001;
// URL interne du backend Flask (en Docker : nom du service, ex. http://flask:5002)
const FLASK_URL = new URL(process.env.FLASK_INTERNAL_URL || "http://127.0.0.1:5002");

// Émet un événement métier vers le moteur de notifications e-mail centralisé (Flask outbox + Resend).
// Non bloquant : un échec d'envoi ne compromet jamais la réservation ou le paiement déjà enregistré.
function emitBusinessNotificationEvent(payload) {
  try {
    if (!payload || !payload.email || !payload.event_type) return;
    const http = require(FLASK_URL.protocol === "https:" ? "https" : "http");
    const body = JSON.stringify(payload);
    const headers = { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) };
    if (process.env.INTERNAL_API_TOKEN) headers["X-Internal-Token"] = process.env.INTERNAL_API_TOKEN;
    const r = http.request(
      { hostname: FLASK_URL.hostname, port: FLASK_URL.port || (FLASK_URL.protocol === "https:" ? 443 : 80), path: "/api/internal/notify-event", method: "POST", headers, timeout: 5000 },
      (resp) => resp.resume()
    );
    r.on("error", (err) => console.error(`[notify-event] Flask injoignable: ${err.message}`));
    r.on("timeout", () => r.destroy());
    r.write(body);
    r.end();
  } catch (e) {
    console.error("[notify-event]", e.message);
  }
}

function getClientNotificationPrefs(db, email) {
  const lower = String(email || "").trim().toLowerCase();
  const c = (db.customers || []).find((x) => String(x.email || "").trim().toLowerCase() === lower);
  if (!c) return null;
  return {
    bookingUpdates: c.notifications?.bookingUpdates !== false,
    paymentNotifications: c.notifications?.paymentNotifications !== false,
    serviceReminders: c.notifications?.serviceReminders !== false,
    promoOffers: c.notifications?.promoOffers !== false,
    marketingConsent: c.notifications?.marketingConsent !== false,
    unsubscribedMarketing: Boolean(c.notifications?.unsubscribedMarketing),
  };
}

// Notifie l'admin (Flask) de chaque message envoyé par un client. Échec = journalisé, jamais bloquant.
function notifyAdminOfClientMessage(payload) {
  try {
    const http = require(FLASK_URL.protocol === "https:" ? "https" : "http");
    const body = JSON.stringify(payload);
    const headers = { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) };
    if (process.env.INTERNAL_API_TOKEN) headers["X-Internal-Token"] = process.env.INTERNAL_API_TOKEN;
    const r = http.request(
      { hostname: FLASK_URL.hostname, port: FLASK_URL.port || (FLASK_URL.protocol === "https:" ? 443 : 80), path: "/api/internal/client-message", method: "POST", headers, timeout: 5000 },
      (resp) => {
        if (resp.statusCode >= 300) console.error(`[notif admin] refusée par Flask (${resp.statusCode})`);
        resp.resume();
      }
    );
    r.on("error", (err) => console.error(`[notif admin] Flask injoignable (${FLASK_URL.origin}): ${err.message}`));
    r.on("timeout", () => r.destroy(new Error("délai dépassé")));
    r.write(body);
    r.end();
  } catch (e) {
    console.error("[notif admin]", e.message);
  }
}

function appendClientNotification(chat, { msgId, title, message, senderName, type, createdAt }) {
  if (!chat) return null;
  chat.clientNotifications = Array.isArray(chat.clientNotifications) ? chat.clientNotifications : [];
  const entry = {
    id: `cnotif-${Date.now()}-${Math.floor(Math.random() * 1000)}`,
    msgId: msgId || null,
    title: String(title || "Nouveau message — Conciergerie 3M").slice(0, 140),
    message: String(message || "").replace(/\s+/g, " ").trim().slice(0, 220),
    senderName: senderName || "Conciergerie VIP 3M",
    type: type || "chat",
    createdAt: createdAt || new Date().toISOString(),
    read: false
  };
  chat.clientNotifications.unshift(entry);
  chat.clientNotifications = chat.clientNotifications.slice(0, 50);
  return entry;
}
// Même variable que Flask (EXPRESS_DB_JSON) pour partager le fichier ; défaut inchangé
const DB_PATH = process.env.EXPRESS_DB_JSON || path.join(__dirname, "data", "db.json");
const SALT = "3M_SERVICES_SALT_2026";

// Built-in JSON body parser with 50mb limit for uploads and base64 images
app.use(express.json({ limit: "50mb" }));
app.use(express.urlencoded({ limit: "50mb", extended: true }));

// Uploads directory
const UPLOADS_DIR = path.join(__dirname, "../public/uploads");
if (!fs.existsSync(UPLOADS_DIR)) {
  fs.mkdirSync(UPLOADS_DIR, { recursive: true });
}
app.use("/uploads", express.static(UPLOADS_DIR));

// CORS Middleware
app.use((req, res, next) => {
  res.header("Access-Control-Allow-Origin", "*");
  res.header(
    "Access-Control-Allow-Methods",
    "GET, POST, PUT, DELETE, PATCH, OPTIONS"
  );
  res.header(
    "Access-Control-Allow-Headers",
    "Origin, X-Requested-With, Content-Type, Accept, Authorization"
  );
  if (req.method === "OPTIONS") {
    return res.sendStatus(200);
  }
  next();
});

// Request logger
app.use((req, res, next) => {
  console.log(`[${new Date().toISOString()}] ${req.method} ${req.url}`);
  next();
});

// Database Helpers
// Lecture sûre : si le fichier existe mais est illisible (écriture concurrente), on réessaie,
// puis on lève une erreur. JAMAIS de base vide renvoyée à la place : la prochaine écriture
// effacerait toutes les données (conversations, réservations, clients).
function readDb() {
  if (!fs.existsSync(DB_PATH)) {
    return { admin: {}, cars: [], bookings: [], contacts: [], subscribers: [] };
  }
  let lastErr;
  for (let attempt = 0; attempt < 5; attempt++) {
    try {
      return JSON.parse(fs.readFileSync(DB_PATH, "utf8"));
    } catch (err) {
      lastErr = err;
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 40); // pause 40 ms
    }
  }
  console.error("Erreur lecture db.json (données conservées, opération annulée):", lastErr);
  const e = new Error("Base de données temporairement indisponible, réessayez.");
  e.status = 503;
  throw e;
}

// Écriture atomique : fichier temporaire puis renommage (jamais de fichier à moitié écrit).
function writeDb(data) {
  const tmp = `${DB_PATH}.${process.pid}.${Date.now()}.tmp`;
  try {
    fs.mkdirSync(path.dirname(DB_PATH), { recursive: true });
    fs.writeFileSync(tmp, JSON.stringify(data, null, 2), "utf8");
    fs.renameSync(tmp, DB_PATH);
    return true;
  } catch (err) {
    try { fs.unlinkSync(tmp); } catch (_) {}
    console.error("Erreur écriture db.json:", err);
    return false;
  }
}

function hashPassword(pass) {
  return crypto.createHash("sha256").update(pass + SALT).digest("hex");
}

// In-memory active tokens
const activeTokens = new Map();

function generateToken(user) {
  const token = crypto.randomBytes(32).toString("hex");
  activeTokens.set(token, {
    userId: user.id,
    email: user.email,
    name: user.name,
    role: user.role,
    expiresAt: Date.now() + 24 * 60 * 60 * 1000 // 24 hours
  });
  return token;
}

// Authentication Middleware
function authenticateToken(req, res, next) {
  const authHeader = req.headers["authorization"];
  const token = authHeader && authHeader.split(" ")[1];

  if (!token) {
    return res.status(401).json({ error: "Accès refusé. Jeton d'authentification manquant." });
  }

  const session = activeTokens.get(token);
  if (!session || session.expiresAt < Date.now()) {
    if (session) activeTokens.delete(token);
    return res.status(403).json({ error: "Session expirée ou invalide. Veuillez vous reconnecter." });
  }

  req.user = session;
  next();
}

/* ==========================================================================
   PUBLIC & HEALTH ROUTES
   ========================================================================== */

app.get("/api/health", (req, res) => {
  res.json({
    status: "ok",
    service: "3M SERVICES Car Rental API",
    port: PORT,
    timestamp: new Date().toISOString()
  });
});

// Apple iOS Web Clip configuration profile — inline header triggers native iOS Safari permission popup
app.get("/api/install/ios.mobileconfig", (req, res) => {
  const profilePath = path.join(__dirname, "data", "3m-services.mobileconfig");
  if (!fs.existsSync(profilePath)) {
    return res.status(404).send("iOS install profile not found.");
  }
  res.setHeader("Content-Type", "application/x-apple-aspen-config; charset=utf-8");
  res.setHeader("Content-Disposition", 'inline; filename="3M-Services.mobileconfig"');
  res.setHeader("Cache-Control", "no-store");
  return res.sendFile(profilePath);
});

/* ==========================================================================
   AUTH ROUTES
   ========================================================================== */

app.post("/api/auth/login", (req, res) => {
  const { email, password } = req.body;
  if (!email || !password) {
    return res.status(400).json({ error: "Veuillez fournir un email et un mot de passe." });
  }

  const db = readDb();
  const admin = db.admin;

  if (!admin || !admin.email) {
    return res.status(500).json({ error: "Compte administrateur non configuré." });
  }

  const inputHash = hashPassword(password);
  const emailMatch = admin.email.trim().toLowerCase() === email.trim().toLowerCase();
  const passMatch = admin.passwordHash === inputHash;

  if (!emailMatch || !passMatch) {
    return res.status(401).json({ error: "Email ou mot de passe incorrect." });
  }

  const token = generateToken(admin);
  res.json({
    token,
    user: {
      id: admin.id,
      name: admin.name,
      email: admin.email,
      phone: admin.phone,
      role: admin.role
    }
  });
});

app.get("/api/auth/me", authenticateToken, (req, res) => {
  res.json({ user: req.user });
});

app.post("/api/auth/change-password", authenticateToken, (req, res) => {
  const { currentPassword, newPassword } = req.body;
  if (!currentPassword || !newPassword) {
    return res.status(400).json({ error: "Tous les champs sont obligatoires." });
  }

  const db = readDb();
  if (db.admin.passwordHash !== hashPassword(currentPassword)) {
    return res.status(400).json({ error: "Le mot de passe actuel est erroné." });
  }

  db.admin.passwordHash = hashPassword(newPassword);
  writeDb(db);
  res.json({ success: true, message: "Mot de passe modifié avec succès." });
});

/* ==========================================================================
   HELPERS FOR BOOKING & AUDIT LOGS & CONFLICTS
   ========================================================================== */

function logActivity(action, details, user = "Administrateur") {
  const db = readDb();
  db.activity_logs = db.activity_logs || [];
  const entry = {
    id: `ACT-${Date.now()}-${Math.floor(Math.random() * 1000)}`,
    action,
    details,
    user,
    timestamp: new Date().toISOString()
  };
  db.activity_logs.unshift(entry);
  if (db.activity_logs.length > 250) {
    db.activity_logs = db.activity_logs.slice(0, 250);
  }
  writeDb(db);
  return entry;
}

function checkCarConflict(carNameOrId, startDate, endDate, excludeBookingId = null) {
  const db = readDb();
  const bookings = db.bookings || [];
  const cars = db.cars || [];
  if (!carNameOrId || !startDate || !endDate) return null;

  // Immediate vehicle status check (Maintenance blocks immediately per Page 13)
  const targetCar = cars.find(
    (c) =>
      (c.id && carNameOrId && String(c.id) === String(carNameOrId)) ||
      (c.name && carNameOrId && c.name.toLowerCase().trim() === String(carNameOrId).toLowerCase().trim())
  );
  if (targetCar) {
    const maintStatuses = [
      "En maintenance",
      "Under maintenance",
      "Indisponible",
      "Unavailable",
      "Hors service"
    ];
    if (maintStatuses.includes(targetCar.status)) {
      return {
        conflict: true,
        reason: "maintenance",
        message: `Véhicule indisponible : ${targetCar.name} est actuellement "${targetCar.status}". Aucune réservation ne peut être engagée sur ce véhicule.`
      };
    }
  }

  const newStart = new Date(startDate).getTime();
  const newEnd = new Date(endDate).getTime();

  for (const b of bookings) {
    if (excludeBookingId && b.id === excludeBookingId) continue;
    // Only check active or confirmed bookings that block vehicle
    if (["Annulée", "Rejetée", "Terminée", "Cancelled", "Rejected", "Completed"].includes(b.status)) continue;

    const sameCar =
      (b.carId && carNameOrId && String(b.carId) === String(carNameOrId)) ||
      (b.carName && carNameOrId && b.carName.toLowerCase().trim() === String(carNameOrId).toLowerCase().trim());

    if (!sameCar) continue;

    const bStart = new Date(b.pickTime).getTime();
    const bEnd = new Date(b.dropTime || b.pickTime).getTime();

    if (newStart <= bEnd && newEnd >= bStart) {
      return {
        conflict: true,
        conflictingBooking: b,
        reason: "booking_overlap",
        message: `Conflit détecté : ${b.carName} est déjà bloqué par ${b.clientName} du ${b.pickTime} au ${b.dropTime || b.pickTime} (Réf : ${b.id}, Statut : ${b.status}).`
      };
    }
  }
  return null;
}

function upsertCustomerFromBooking(booking) {
  const db = readDb();
  db.customers = db.customers || [];
  const phone = (booking.phone || "").trim();
  const email = (booking.email || "").trim().toLowerCase();

  let customer = db.customers.find((c) =>
    (phone && c.phone && c.phone === phone) ||
    (email && c.email && c.email.toLowerCase() === email)
  );

  const now = new Date().toISOString();
  if (customer) {
    if (booking.clientName && (!customer.name || customer.name === "Client 3M")) {
      customer.name = booking.clientName;
    }
    if (booking.email && !customer.email) customer.email = booking.email;
    if (booking.address && !customer.address) customer.address = booking.address;
    if (booking.city && !customer.city) customer.city = booking.city;
    customer.lastBookingAt = now;
  } else {
    customer = {
      id: `CUST-${Date.now()}-${Math.floor(Math.random() * 1000)}`,
      name: booking.clientName || "Client 3M Services",
      phone: booking.phone || "",
      whatsapp: booking.phone || "",
      email: booking.email || "",
      address: booking.address || "",
      city: booking.city || "Yaoundé",
      zipcode: booking.zipcode || "",
      age: booking.age || "",
      marketingConsent: Boolean(booking.marketingConsent),
      createdAt: now,
      lastBookingAt: now,
      status: "Actif",
      notes: ""
    };
    db.customers.push(customer);
  }
  writeDb(db);
  return customer;
}

/* ==========================================================================
   STATS / DASHBOARD OVERVIEW
   ========================================================================== */

app.get("/api/stats", authenticateToken, (req, res) => {
  const db = readDb();
  const bookings = db.bookings || [];
  const cars = db.cars || [];
  const contacts = db.contacts || [];
  const apartments = db.apartments || [];
  const customers = db.customers || [];
  const payments = db.payments || [];
  const activityLogs = db.activity_logs || [];

  const { dateRange } = req.query; // 'today', '7days', '30days', 'month', 'all'
  let filteredBookings = [...bookings];
  const now = new Date();

  if (dateRange === "today") {
    const todayStr = now.toISOString().split("T")[0];
    filteredBookings = bookings.filter((b) => (b.createdAt || "").startsWith(todayStr));
  } else if (dateRange === "7days") {
    const sevenDaysAgo = new Date(now.getTime() - 7 * 24 * 60 * 60 * 1000);
    filteredBookings = bookings.filter((b) => new Date(b.createdAt) >= sevenDaysAgo);
  } else if (dateRange === "30days") {
    const thirtyDaysAgo = new Date(now.getTime() - 30 * 24 * 60 * 60 * 1000);
    filteredBookings = bookings.filter((b) => new Date(b.createdAt) >= thirtyDaysAgo);
  } else if (dateRange === "month") {
    const currentYearMonth = now.toISOString().slice(0, 7);
    filteredBookings = bookings.filter((b) => (b.createdAt || "").startsWith(currentYearMonth));
  }

  const totalBookings = filteredBookings.length;
  const newBookings = filteredBookings.filter((b) => b.status === "Nouvelle" || b.status === "En attente").length;
  const pendingBookings = filteredBookings.filter((b) => b.status === "En attente" || b.status === "En cours d'examen").length;
  const confirmedBookings = filteredBookings.filter((b) => ["Confirmée", "Contrat préparé", "Payée"].includes(b.status)).length;
  const activeRentals = filteredBookings.filter((b) => b.status === "En cours").length;
  const completedBookings = filteredBookings.filter((b) => b.status === "Terminée").length;
  const cancelledBookings = filteredBookings.filter((b) => b.status === "Annulée" || b.status === "Rejetée").length;

  const totalRevenue = filteredBookings
    .filter((b) => ["Confirmée", "Contrat préparé", "Payée", "En cours", "Terminée"].includes(b.status))
    .reduce((acc, curr) => acc + (Number(curr.totalPrice) || 0), 0);

  // Fleet availability counts
  const availableCars = cars.filter((c) => c.status === "Disponible").length;
  const rentedCars = cars.filter((c) => c.status === "Loué").length;
  const reservedCars = cars.filter((c) => c.status === "Réservé").length;
  const maintenanceCars = cars.filter((c) => c.status === "En maintenance").length;
  const neuvesCount = cars.filter((c) => (c.condition && c.condition.includes("Neuve")) || (c.mileage && c.mileage.includes("0 km"))).length;
  const occasionsCount = cars.length - neuvesCount;

  // Upcoming Pick-ups (confirmed or pending, pickTime >= today)
  const todayStr = now.toISOString().split("T")[0];
  const upcomingPickups = bookings
    .filter((b) => b.pickTime && b.pickTime >= todayStr && !["Annulée", "Rejetée", "Terminée"].includes(b.status))
    .sort((a, b) => (a.pickTime || "").localeCompare(b.pickTime || ""))
    .slice(0, 6);

  // Upcoming Returns (active or confirmed, dropTime >= today)
  const upcomingReturns = bookings
    .filter((b) => b.dropTime && b.dropTime >= todayStr && ["En cours", "Confirmée", "Payée"].includes(b.status))
    .sort((a, b) => (a.dropTime || "").localeCompare(b.dropTime || ""))
    .slice(0, 6);

  res.json({
    totalBookings,
    newBookings,
    pendingBookings,
    confirmedBookings,
    activeRentals,
    completedBookings,
    cancelledBookings,
    totalRevenue,
    fleetTotal: cars.length,
    availableCars,
    rentedCars,
    reservedCars,
    maintenanceCars,
    apartmentsTotal: apartments.length,
    totalCustomers: customers.length,
    totalPayments: payments.length,
    neuvesCount,
    occasionsCount,
    totalMessages: contacts.length,
    recentBookings: bookings.slice(0, 8),
    upcomingPickups,
    upcomingReturns,
    recentActivities: (activityLogs || []).slice(0, 10)
  });
});

/* ==========================================================================
   IMAGE UPLOAD ROUTE
   ========================================================================== */

app.post("/api/upload", authenticateToken, (req, res) => {
  try {
    const { imageBase64, filename } = req.body;
    if (!imageBase64) {
      return res.status(400).json({ error: "Aucune image fournie." });
    }
    // If already an absolute or relative path, return directly
    if (!imageBase64.startsWith("data:")) {
      return res.json({ url: imageBase64 });
    }
    const matches = imageBase64.match(/^data:([A-Za-z0-9-+/]+);base64,(.+)$/);
    if (!matches || matches.length !== 3) {
      return res.status(400).json({ error: "Format Base64 invalide." });
    }
    const mime = matches[1].toLowerCase();
    const ext = mime.includes("webp")
      ? "webp"
      : mime.includes("png")
      ? "png"
      : mime.includes("jpeg") || mime.includes("jpg")
      ? "jpg"
      : "png";
    const buffer = Buffer.from(matches[2], "base64");
    const safeName = `upload-${Date.now()}-${Math.floor(Math.random() * 10000)}.${ext}`;
    const filePath = path.join(UPLOADS_DIR, safeName);
    fs.writeFileSync(filePath, buffer);
    res.json({ url: `/uploads/${safeName}` });
  } catch (err) {
    console.error("Upload error:", err);
    res.status(500).json({ error: "Erreur lors de l'enregistrement de l'image." });
  }
});

/* ==========================================================================
   APARTMENTS (MEUBLÉS YAOUNDÉ) ROUTES
   ========================================================================== */

app.get("/api/apartments", (req, res) => {
  const db = readDb();
  const list = (db.apartments || [])
    .filter((a) => a.isPublished !== false && a.status !== "Non publié")
    .sort((a, b) => Number(Boolean(b.isFeatured)) - Number(Boolean(a.isFeatured)));
  res.json(list);
});

app.post("/api/apartments/:id/book", (req, res) => {
  const db = readDb();
  db.apartments = db.apartments || [];
  const idx = db.apartments.findIndex((a) => a.id === req.params.id);
  if (idx === -1) {
    return res.status(404).json({ ok: false, error: "Bien meublé introuvable." });
  }
  const apt = db.apartments[idx];
  if (apt.status === "En maintenance" || apt.status === "Maintenance") {
    return res.status(409).json({ ok: false, error: "Ce bien est actuellement en maintenance." });
  }

  const checkIn = String(req.body.checkIn || "").slice(0, 10);
  const checkOut = String(req.body.checkOut || "").slice(0, 10);
  const guestName = String(req.body.guestName || "").trim().slice(0, 120);
  const guestPhone = String(req.body.guestPhone || "").trim().slice(0, 40);
  const guestEmail = String(req.body.guestEmail || "").trim().slice(0, 120);
  if (!guestName || guestPhone.replace(/\D/g, "").length < 8) {
    return res.status(400).json({ ok: false, error: "Indiquez votre nom et un numéro de téléphone / WhatsApp valide." });
  }
  if (checkIn && checkIn < new Date().toISOString().slice(0, 10)) {
    return res.status(400).json({ ok: false, error: "La date d'arrivée est déjà passée." });
  }

  if (!checkIn || !checkOut || checkOut <= checkIn) {
    return res.status(400).json({ ok: false, error: "La date de départ doit être postérieure à la date d'arrivée." });
  }

  const booked = Array.isArray(apt.bookedDates) ? apt.bookedDates : [];
  const overlap = booked.find(
    (b) => b.status !== "cancelled" && b.checkIn < checkOut && b.checkOut > checkIn
  );
  if (overlap) {
    return res.status(409).json({
      ok: false,
      error: `Dates indisponibles : ce bien est déjà réservé du ${overlap.checkIn} au ${overlap.checkOut}.`
    });
  }

  const nights = Math.max(1, Math.round((new Date(checkOut) - new Date(checkIn)) / 86400000));
  const minStay = Number(apt.minStayNights || 1);
  if (nights < minStay) {
    return res.status(400).json({ ok: false, error: `Séjour minimum requis : ${minStay} nuit(s).` });
  }

  // Tarif réel du bien ; inconnu => montant à confirmer par la conciergerie (aucun prix inventé)
  const nightly = Number(apt.nightlyRate) || Number(String(apt.price || "").split("/")[0].replace(/[^0-9]/g, "")) || 0;
  const totalAmount = nightly ? nightly * nights + Number(apt.cleaningFee || 0) : 0;
  const ref = `3M-STAY-${Date.now().toString().slice(-6)}`;

  booked.push({ ref, checkIn, checkOut, status: "confirmed", guestName });
  apt.bookedDates = booked;
  const todayStr = new Date().toISOString().slice(0, 10);
  apt.status = checkIn <= todayStr && todayStr < checkOut ? "Occupé" : "Réservé";
  db.apartments[idx] = apt;

  db.bookings = db.bookings || [];
  db.bookings.unshift({
    id: ref,
    clientName: guestName,
    phone: guestPhone,
    carName: apt.title,
    itemCategory: "Bien Meublé",
    pickTime: checkIn,
    dropTime: checkOut,
    totalPrice: totalAmount,
    status: "Confirmée",
    createdAt: new Date().toISOString()
  });

  // La réservation arrive dans la conversation du client : la conciergerie continue l'échange là
  const fr = (d) => d.split("-").reverse().join("/");
  const chatText =
    `🏠 Réservation de séjour ${ref}\n` +
    `• Logement : ${apt.title}\n` +
    `• Dates : du ${fr(checkIn)} au ${fr(checkOut)} (${nights} nuit${nights > 1 ? "s" : ""})\n` +
    `• Montant : ${totalAmount ? `${totalAmount.toLocaleString("fr-FR")} FCFA` : "à confirmer par la conciergerie"}\n` +
    `• Client : ${guestName} — ${guestPhone}`;
  const thread = appendClientChatMessage(db, {
    clientId: req.body.clientId,
    guestId: req.body.guestId,
    name: guestName,
    phone: guestPhone,
    email: guestEmail,
    text: chatText,
    source: "apartment_booking"
  });
  if (!writeDb(db)) {
    return res.status(500).json({ ok: false, error: "Réservation non enregistrée, réessayez." });
  }
  notifyAdminOfClientMessage({
    kind: "apartment_booking", name: guestName, phone: guestPhone, email: guestEmail, text: chatText, ref,
    threadId: thread.id, accountNumber: String(req.body.clientId || "")
  });

  // Mirror into Flask SQLite calendar asynchronously if Flask is running locally
  try {
    const http = require("http");
    const payload = JSON.stringify({ apartmentId: apt.id, checkIn, checkOut, guestName, guestPhone });
    const fReq = http.request(
      { hostname: FLASK_URL.hostname, port: FLASK_URL.port || 80, path: "/api/public/apartment-bookings", method: "POST", headers: { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(payload) } },
      () => {}
    );
    fReq.on("error", (err) => console.error(`[sync Flask] réservation appartement non synchronisée (${FLASK_URL.origin}): ${err.message}`));
    fReq.write(payload);
    fReq.end();
  } catch (e) {
    // ignore optional mirror error
  }

  if (guestEmail) {
    emitBusinessNotificationEvent({
      event_type: "apartment_request_received",
      email: guestEmail,
      reference: ref,
      idempotency_key: `apt_req:${ref}`,
      preferences: getClientNotificationPrefs(db, guestEmail),
      data: {
        name: guestName,
        reference: ref,
        apartment: apt.title || apt.name || apt.id,
        pickup_date: checkIn,
        return_date: checkOut,
        amount: `${Number(totalAmount || 0).toLocaleString("fr-FR")} FCFA`,
      },
    });
  }

  return res.status(201).json({ ok: true, bookingRef: ref, nights, totalAmount, chatId: thread.id });
});

app.get("/api/apartments/:id", (req, res) => {
  const db = readDb();
  const apt = (db.apartments || []).find((a) => a.id === req.params.id);
  if (!apt) {
    return res.status(404).json({ error: "Appartement introuvable." });
  }
  res.json(apt);
});

app.post("/api/apartments", authenticateToken, (req, res) => {
  const db = readDb();
  db.apartments = db.apartments || [];
  const imagePath = req.body.image || req.body.img || "/Asset/appartements/appartement-meuble-suite-parentale.webp";
  const newApt = {
    id: `apt-${Date.now()}`,
    title: req.body.title || "Appartement Meublé 3M Services",
    type: req.body.type || "T3 Meublé Haut Standing",
    location: req.body.location || "Tsinga (Face FECAFOOT), Yaoundé",
    rooms: req.body.rooms || "2 Chambres • Salon • Salle de bain",
    price: req.body.price || "65 000 FCFA / nuitée",
    photosCount: Number(req.body.photosCount) || 1,
    image: imagePath,
    img: imagePath,
    status: req.body.status || "Disponible",
    description: req.body.description || ""
  };
  db.apartments.unshift(newApt);
  writeDb(db);
  res.status(201).json(newApt);
});

app.put("/api/apartments/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.apartments = db.apartments || [];
  const index = db.apartments.findIndex((a) => a.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Appartement introuvable." });
  }
  const imagePath = req.body.image || req.body.img || db.apartments[index].image;
  const updated = {
    ...db.apartments[index],
    ...req.body,
    id: req.params.id,
    image: imagePath,
    img: imagePath
  };
  db.apartments[index] = updated;
  writeDb(db);
  res.json(updated);
});

app.delete("/api/apartments/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.apartments = db.apartments || [];
  const initialLen = db.apartments.length;
  db.apartments = db.apartments.filter((a) => a.id !== req.params.id);
  if (db.apartments.length === initialLen) {
    return res.status(404).json({ error: "Appartement introuvable." });
  }
  writeDb(db);
  res.json({ success: true, message: "Appartement supprimé." });
});

/* ==========================================================================
   VEHICLES / CARS ROUTES
   ========================================================================== */

app.get("/api/cars", (req, res) => {
  const db = readDb();
  let cars = db.cars || [];
  const { status, category, search } = req.query;

  if (status) {
    cars = cars.filter((c) => c.status && c.status.toLowerCase() === status.toLowerCase());
  }
  if (category) {
    cars = cars.filter((c) => c.category && c.category.toLowerCase().includes(category.toLowerCase()));
  }
  if (search) {
    const q = search.toLowerCase();
    cars = cars.filter(
      (c) =>
        (c.name && c.name.toLowerCase().includes(q)) ||
        (c.mark && c.mark.toLowerCase().includes(q)) ||
        (c.model && c.model.toLowerCase().includes(q))
    );
  }

  res.json(cars);
});

app.get("/api/promo-cars", (req, res) => {
  const db = readDb();
  const allCars = db.cars || [];
  // Return cars marked as isPromo === true by admin
  const promoCars = allCars.filter((c) => c.isPromo === true);
  res.json(promoCars);
});

app.get("/api/cars/:id", (req, res) => {
  const db = readDb();
  const car = (db.cars || []).find((c) => c.id === req.params.id);
  if (!car) {
    return res.status(404).json({ error: "Véhicule introuvable." });
  }
  res.json(car);
});

app.post("/api/cars", authenticateToken, (req, res) => {
  const db = readDb();
  const pricePerDay = Number(req.body.pricePerDay) || 50000;
  const imagePath = req.body.image || req.body.img || "/images/cars-big/toyotacamry.jpg";
  const brandName = req.body.brand || req.body.mark || "Toyota";
  const newCar = {
    id: `car-${Date.now()}`,
    name: req.body.name || "Véhicule 3M SERVICES",
    model: req.body.model || req.body.name || "",
    mark: brandName,
    brand: brandName,
    category: req.body.category || "SUV 4x4",
    year: req.body.year ? String(req.body.year) : new Date().getFullYear().toString(),
    condition: req.body.condition || "Occasion Certifiée",
    mileage: req.body.mileage || "Faible kilométrage certifié",
    pricePerDay: pricePerDay,
    price: req.body.price || `À partir de ${pricePerDay.toLocaleString("fr-FR")} FCFA / jour`,
    doors: req.body.doors ? String(req.body.doors) : "5",
    seats: req.body.seats ? String(req.body.seats) : "5 places",
    transmission: req.body.transmission || "Automatique",
    fuel: req.body.fuel || "Essence",
    air: req.body.air || "Oui",
    status: req.body.status || "Disponible",
    plate: req.body.plate || "CE-000-XX",
    img: imagePath,
    image: imagePath,
    description: req.body.description || ""
  };

  db.cars.unshift(newCar);
  writeDb(db);
  res.status(201).json(newCar);
});

app.put("/api/cars/:id", authenticateToken, (req, res) => {
  const db = readDb();
  const index = (db.cars || []).findIndex((c) => c.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Véhicule introuvable." });
  }

  const existing = db.cars[index];
  const brandName = req.body.brand || req.body.mark || existing.brand || existing.mark;
  const imagePath = req.body.image || req.body.img || existing.image || existing.img;
  const pricePerDay = req.body.pricePerDay ? Number(req.body.pricePerDay) : existing.pricePerDay;

  const updated = {
    ...existing,
    ...req.body,
    id: req.params.id,
    mark: brandName,
    brand: brandName,
    image: imagePath,
    img: imagePath,
    pricePerDay: pricePerDay,
    price: req.body.price || (pricePerDay ? `À partir de ${pricePerDay.toLocaleString("fr-FR")} FCFA / jour` : existing.price)
  };

  db.cars[index] = updated;
  writeDb(db);
  res.json(updated);
});

app.patch("/api/cars/:id/status", authenticateToken, (req, res) => {
  const { status } = req.body;
  if (!status) {
    return res.status(400).json({ error: "Nouveau statut requis." });
  }
  const db = readDb();
  const car = (db.cars || []).find((c) => c.id === req.params.id);
  if (!car) {
    return res.status(404).json({ error: "Véhicule introuvable." });
  }
  car.status = status;
  writeDb(db);
  res.json(car);
});

const handleCarPromoToggle = (req, res) => {
  const { isPromo, promoPrice, regularPrice, promoBadge, promoDescription } = req.body;
  const db = readDb();
  const searchKey = (req.params.id || "").toLowerCase().trim();
  const index = (db.cars || []).findIndex((c) => {
    if (!c) return false;
    if (c.id && c.id.toLowerCase() === searchKey) return true;
    if (c.name && c.name.toLowerCase().includes(searchKey)) return true;
    if (searchKey && c.name && searchKey.includes(c.name.toLowerCase())) return true;
    return false;
  });

  if (index === -1) {
    return res.status(404).json({ error: "Véhicule introuvable." });
  }

  const existing = db.cars[index];
  const updatedPromoStatus = isPromo !== undefined ? Boolean(isPromo) : !existing.isPromo;

  db.cars[index] = {
    ...existing,
    isPromo: updatedPromoStatus,
    promoPrice: promoPrice !== undefined ? Number(promoPrice) : (existing.promoPrice || existing.pricePerDay || 80000),
    regularPrice: regularPrice !== undefined ? Number(regularPrice) : (existing.regularPrice || Math.round((existing.promoPrice || existing.pricePerDay || 80000) * 1.2)),
    promoBadge: promoBadge !== undefined ? promoBadge : (existing.promoBadge || "OFFRE PROMO VIP"),
    promoDescription: promoDescription !== undefined ? promoDescription : existing.promoDescription
  };
  writeDb(db);
  res.json({ success: true, car: db.cars[index] });
};

app.patch("/api/cars/:id/promo", authenticateToken, handleCarPromoToggle);
app.post("/api/cars/:id/promo", authenticateToken, handleCarPromoToggle);

app.delete("/api/cars/:id", authenticateToken, (req, res) => {
  const db = readDb();
  const initialLength = (db.cars || []).length;
  db.cars = (db.cars || []).filter((c) => c.id !== req.params.id);
  if (db.cars.length === initialLength) {
    return res.status(404).json({ error: "Véhicule introuvable." });
  }
  writeDb(db);
  res.json({ success: true, message: "Véhicule supprimé." });
});

/* ==========================================================================
   FLEET AVAILABILITY & CONFLICT PREVENTION (PHASE C)
   ========================================================================== */

app.get("/api/fleet/availability", (req, res) => {
  const { carName, carId, pickTime, dropTime, bookingId } = req.query;
  const conflict = checkCarConflict(carId || carName, pickTime, dropTime, bookingId);
  if (conflict) {
    return res.json({ available: false, ...conflict });
  }
  res.json({ available: true, message: "Véhicule disponible sur cette période." });
});

/* ==========================================================================
   BOOKINGS / RÉSERVATIONS ROUTES
   ========================================================================== */

app.get("/api/bookings", authenticateToken, (req, res) => {
  const db = readDb();
  let bookings = db.bookings || [];
  const { status, search, vehicle, pickDate, location } = req.query;

  if (status && status !== "Toutes" && status !== "all") {
    bookings = bookings.filter((b) => b.status && b.status.toLowerCase() === status.toLowerCase());
  }

  if (vehicle && vehicle !== "Toutes" && vehicle !== "all") {
    bookings = bookings.filter((b) => b.carName && b.carName.toLowerCase().includes(vehicle.toLowerCase()));
  }

  if (pickDate) {
    bookings = bookings.filter((b) => b.pickTime && b.pickTime.startsWith(pickDate));
  }

  if (location && location !== "Toutes") {
    bookings = bookings.filter((b) => (b.pickUp && b.pickUp.includes(location)) || (b.dropOff && b.dropOff.includes(location)));
  }

  if (search) {
    const q = search.toLowerCase();
    bookings = bookings.filter(
      (b) =>
        (b.id && b.id.toLowerCase().includes(q)) ||
        (b.clientName && b.clientName.toLowerCase().includes(q)) ||
        (b.phone && b.phone.includes(q)) ||
        (b.carName && b.carName.toLowerCase().includes(q)) ||
        (b.email && b.email.toLowerCase().includes(q))
    );
  }

  res.json(bookings);
});

app.get("/api/bookings/:id", authenticateToken, (req, res) => {
  const db = readDb();
  const booking = (db.bookings || []).find((b) => b.id === req.params.id);
  if (!booking) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }
  // Also attach vehicle details from fleet if available
  const car = (db.cars || []).find(
    (c) => (booking.carId && c.id === booking.carId) || (booking.carName && c.name && c.name.toLowerCase() === booking.carName.toLowerCase())
  );
  // Also attach payments and contract if exists
  const payments = (db.payments || []).filter((p) => p.bookingId === booking.id);
  const contract = (db.contracts || []).find((c) => c.bookingId === booking.id);

  res.json({ ...booking, carDetails: car || null, payments, contract: contract || null });
});

// PUBLIC or AUTHENTICATED creation of bookings
app.post("/api/bookings", (req, res) => {
  const db = readDb();
  const year = new Date().getFullYear();
  const count = (db.bookings || []).length + 1;
  const refCode = `3M-RES-${year}-${String(count).padStart(3, "0")}`;

  const clientName = req.body.clientName || `${req.body.name || ""} ${req.body.lastName || ""}`.trim() || "Client 3M Services";
  const days = Number(req.body.days) || 1;
  const pricePerDay = Number(req.body.pricePerDay) || 50000;
  const totalPrice = Number(req.body.totalPrice) || days * pricePerDay;

  const newBooking = {
    id: refCode,
    clientName,
    firstName: req.body.firstName || req.body.name || "",
    lastName: req.body.lastName || "",
    phone: req.body.phone || "+237",
    whatsapp: req.body.whatsapp || req.body.phone || "+237",
    age: req.body.age || "",
    email: req.body.email || "",
    address: req.body.address || "",
    city: req.body.city || "Yaoundé",
    zipcode: req.body.zipcode || "",
    marketingConsent: Boolean(req.body.marketingConsent),
    carName: req.body.carName || req.body.carType || "Toyota Prado VIP",
    carId: req.body.carId || "",
    rentalType: req.body.rentalType || "Avec Chauffeur",
    pickUp: req.body.pickUp || "Yaoundé-Nsimalen",
    dropOff: req.body.dropOff || "Yaoundé-Centre",
    pickTime: req.body.pickTime || new Date().toISOString().split("T")[0],
    dropTime: req.body.dropTime || "",
    days,
    pricePerDay,
    totalPrice,
    agreedPrice: totalPrice,
    deposit: 0,
    paidAmount: 0,
    balance: totalPrice,
    paymentStatus: "En attente",
    status: req.body.status || "En attente",
    source: "Site Web",
    withDriver: req.body.withDriver !== false,
    assignedDriverId: "",
    internalNotes: req.body.notes ? [{ id: `nt-${Date.now()}`, text: req.body.notes, author: "Système", createdAt: new Date().toISOString() }] : [],
    statusHistory: [
      {
        status: req.body.status || "En attente",
        changedAt: new Date().toISOString(),
        changedBy: req.user ? req.user.name || req.user.email : "Client (Formulaire Web)",
        note: "Création initiale de la réservation"
      }
    ],
    createdAt: new Date().toISOString()
  };

  db.bookings = db.bookings || [];
  db.bookings.unshift(newBooking);
  writeDb(db);

  // Auto-upsert into customer database
  upsertCustomerFromBooking(newBooking);

  // Log activity
  logActivity("NOUVELLE_RÉSERVATION", `Réservation ${refCode} créée pour ${clientName} (${newBooking.carName})`, "Site Web");

  if (newBooking.clientEmail) {
    emitBusinessNotificationEvent({
      event_type: "booking_request_received",
      email: newBooking.clientEmail,
      reference: refCode,
      idempotency_key: `booking_req:${newBooking.id}`,
      preferences: getClientNotificationPrefs(db, newBooking.clientEmail),
      data: {
        name: clientName,
        reference: refCode,
        vehicle: newBooking.carName,
        pickup_date: newBooking.pickTime,
        return_date: newBooking.dropTime,
        location: newBooking.pickUp || "",
        amount: `${Number(totalPrice || 0).toLocaleString("fr-FR")} FCFA`,
      },
    });
  }

  res.status(201).json(newBooking);
});

// Update booking status with audit history and conflict detection (Phase C & E)
app.put("/api/bookings/:id/status", authenticateToken, (req, res) => {
  const { status, note, forceOverride } = req.body;
  const validStatuses = [
    // 9 Official Lifecycle Statuses (FR & EN per Page 7 & 13)
    "Demande reçue",
    "Request received",
    "En attente",
    "En discussion",
    "Under discussion",
    "En cours d'examen",
    "En attente de paiement",
    "Awaiting payment",
    "Paiement en vérification",
    "Payment under verification",
    "Confirmée",
    "Confirmed",
    "Prêt pour départ",
    "Ready for pickup",
    "Contrat préparé",
    "Payée",
    "En cours",
    "Ongoing",
    "Terminée",
    "Completed",
    "Annulée",
    "Rejetée",
    "Cancelled",
    "Rejected"
  ];

  if (!status || !validStatuses.includes(status)) {
    return res.status(400).json({ error: `Statut invalide. Statuts autorisés : ${validStatuses.join(", ")}` });
  }

  const db = readDb();
  const index = (db.bookings || []).findIndex((b) => b.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }

  const booking = db.bookings[index];

  // Conflict detection before confirming or activating
  const blockingStatuses = ["Confirmée", "Confirmed", "En cours", "Ongoing", "Prêt pour départ", "Ready for pickup"];
  if (blockingStatuses.includes(status) && !forceOverride) {
    const conflict = checkCarConflict(booking.carId || booking.carName, booking.pickTime, booking.dropTime, booking.id);
    if (conflict) {
      return res.status(409).json({
        error: conflict.message,
        conflict: true,
        conflictingBooking: conflict.conflictingBooking,
        reason: conflict.reason || "booking_overlap"
      });
    }
  }

  const previousStatus = booking.status;
  booking.status = status;
  booking.statusHistory = booking.statusHistory || [];
  booking.statusHistory.push({
    status,
    previousStatus,
    changedAt: new Date().toISOString(),
    changedBy: req.user ? req.user.name || req.user.email : "Administrateur",
    note: note || `Statut mis à jour : ${previousStatus} → ${status}`
  });

  // Update vehicle fleet status (5 Fleet Statuses per Page 7)
  const isOngoing = ["En cours", "Ongoing"].includes(status);
  const isCompleted = ["Terminée", "Completed"].includes(status);
  const isConfirmed = ["Confirmée", "Confirmed"].includes(status);
  const isCancelled = ["Annulée", "Rejetée", "Cancelled", "Rejected"].includes(status);

  if (booking.carName || booking.carId) {
    const carIdx = (db.cars || []).findIndex(
      (c) => (booking.carId && String(c.id) === String(booking.carId)) || (c.name && c.name.toLowerCase() === (booking.carName || "").toLowerCase())
    );
    if (carIdx !== -1) {
      if (isOngoing) {
        db.cars[carIdx].status = "Loué";
      } else if (isCompleted) {
        if (db.cars[carIdx].status === "Loué" || db.cars[carIdx].status === "Réservé") {
          db.cars[carIdx].status = "Disponible";
        }
      } else if (isConfirmed && db.cars[carIdx].status === "Disponible") {
        db.cars[carIdx].status = "Réservé";
      } else if (isCancelled && db.cars[carIdx].status === "Réservé") {
        db.cars[carIdx].status = "Disponible";
      }
    }
  }

  db.bookings[index] = booking;
  writeDb(db);

  logActivity(
    "STATUT_RÉSERVATION",
    `Réservation ${booking.id} : ${previousStatus} → ${status}`,
    req.user ? req.user.name || req.user.email : "Admin"
  );

  const clientEmail = booking.clientEmail || booking.email || "";
  if (clientEmail) {
    const ref = booking.refCode || booking.id;
    let evType = "booking_modified";
    if (isConfirmed) evType = "booking_confirmed";
    else if (isOngoing) evType = "mission_started";
    else if (isCompleted) evType = "mission_completed";
    else if (isCancelled) evType = String(status).toLowerCase().includes("rejet") || String(status).toLowerCase().includes("reject") ? "booking_rejected" : "booking_cancelled";

    emitBusinessNotificationEvent({
      event_type: evType,
      email: clientEmail,
      reference: ref,
      idempotency_key: `booking_status:${booking.id}:${status}:${Date.now().toString().slice(0, -3)}`,
      preferences: getClientNotificationPrefs(db, clientEmail),
      data: {
        name: booking.clientName || "Client VIP",
        reference: ref,
        vehicle: booking.carName || "Véhicule VIP",
        pickup_date: booking.pickTime || "",
        return_date: booking.dropTime || "",
        status,
        change_summary: note || `${previousStatus} → ${status}`,
      },
    });
    if (isCompleted) {
      emitBusinessNotificationEvent({
        event_type: "review_request",
        email: clientEmail,
        reference: ref,
        idempotency_key: `review_req:${booking.id}`,
        preferences: getClientNotificationPrefs(db, clientEmail),
        data: {
          name: booking.clientName || "Client VIP",
          reference: ref,
          vehicle: booking.carName || "Véhicule VIP",
          action_url: "https://3mservice.shop/account/dashboard",
          action_label: "Noter mon trajet / Laisser un avis",
        },
      });
    }
  }

  res.json({ success: true, booking });
});

// Add internal admin note to a booking
app.post("/api/bookings/:id/notes", authenticateToken, (req, res) => {
  const { text } = req.body;
  if (!text || !text.trim()) {
    return res.status(400).json({ error: "Le texte de la note est requis." });
  }

  const db = readDb();
  const index = (db.bookings || []).findIndex((b) => b.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }

  const noteObj = {
    id: `note-${Date.now()}`,
    text: text.trim(),
    author: req.user ? req.user.name || req.user.email : "Admin 3M",
    createdAt: new Date().toISOString()
  };

  db.bookings[index].internalNotes = db.bookings[index].internalNotes || [];
  db.bookings[index].internalNotes.push(noteObj);
  writeDb(db);

  logActivity(
    "NOTE_INTERNE",
    `Nouvelle note ajoutée sur la réservation ${db.bookings[index].id}`,
    req.user ? req.user.name || req.user.email : "Admin"
  );

  res.status(201).json(noteObj);
});

app.put("/api/bookings/:id", authenticateToken, (req, res) => {
  const db = readDb();
  const index = (db.bookings || []).findIndex((b) => b.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }

  db.bookings[index] = { ...db.bookings[index], ...req.body, id: req.params.id };
  writeDb(db);
  const updatedBk = db.bookings[index];
  const updEmail = updatedBk.clientEmail || updatedBk.email || "";
  if (updEmail) {
    emitBusinessNotificationEvent({
      event_type: "booking_modified",
      email: updEmail,
      reference: updatedBk.refCode || updatedBk.id,
      idempotency_key: `booking_upd:${updatedBk.id}:${Date.now().toString().slice(0, -3)}`,
      preferences: getClientNotificationPrefs(db, updEmail),
      data: {
        name: updatedBk.clientName || "Client VIP",
        reference: updatedBk.refCode || updatedBk.id,
        vehicle: updatedBk.carName || "Véhicule VIP",
        pickup_date: updatedBk.pickTime || "",
        return_date: updatedBk.dropTime || "",
        status: updatedBk.status || "",
      },
    });
  }
  res.json(updatedBk);
});

app.delete("/api/bookings/:id", authenticateToken, (req, res) => {
  const db = readDb();
  const initialLength = (db.bookings || []).length;
  const deleted = (db.bookings || []).find((b) => b.id === req.params.id);
  db.bookings = (db.bookings || []).filter((b) => b.id !== req.params.id);
  if (db.bookings.length === initialLength) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }
  writeDb(db);

  if (deleted) {
    logActivity("SUPPRESSION_RÉSERVATION", `Réservation ${deleted.id} supprimée`, req.user ? req.user.name : "Admin");
  }

  res.json({ success: true, message: "Réservation supprimée." });
});

/* ==========================================================================
   IN-PLATFORM LIVE CHAT TIED TO BOOKINGS (PHASE D)
   ========================================================================== */

app.get("/api/bookings/:id/messages", (req, res) => {
  const db = readDb();
  const booking = (db.bookings || []).find((b) => b.id === req.params.id);
  if (!booking) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }
  res.json({
    bookingId: booking.id,
    clientName: booking.clientName,
    status: booking.status,
    messages: booking.messages || []
  });
});

app.post("/api/bookings/:id/messages", (req, res) => {
  const { text, sender, role } = req.body;
  if (!text || !text.trim()) {
    return res.status(400).json({ error: "Le message ne peut pas être vide." });
  }

  const db = readDb();
  const index = (db.bookings || []).findIndex((b) => b.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }

  const booking = db.bookings[index];
  const newMsg = {
    id: `msg-${Date.now()}-${Math.floor(Math.random() * 1000)}`,
    text: text.trim(),
    sender: sender || (role === "staff" ? "Conciergerie 3M Services" : booking.clientName || "Client"),
    role: role || (req.user ? "staff" : "client"),
    timestamp: new Date().toISOString()
  };

  booking.messages = booking.messages || [];
  booking.messages.push(newMsg);

  // Transition status to "En discussion" if it's currently a new request
  if (["Demande reçue", "En attente", "Request received"].includes(booking.status)) {
    booking.status = "En discussion";
    booking.statusHistory = booking.statusHistory || [];
    booking.statusHistory.push({
      status: "En discussion",
      changedAt: new Date().toISOString(),
      changedBy: newMsg.sender,
      note: "Discussion engagée via la messagerie intégrée 3M Services"
    });
  }

  db.bookings[index] = booking;
  writeDb(db);
  if (newMsg.role === "client") {
    notifyAdminOfClientMessage({
      kind: "booking",
      name: booking.clientName || newMsg.sender || "Client",
      phone: booking.phone || booking.clientPhone || "",
      text: newMsg.text,
      ref: booking.id,
    });
  }

  logActivity(
    "CHAT_MESSAGE",
    `Message sur la réservation ${booking.id} (${newMsg.role})`,
    newMsg.sender
  );

  res.status(201).json(newMsg);
});

/* ==========================================================================
   OFFICIAL 3M SERVICES VOUCHER & QR VERIFICATION (PHASE E)
   ========================================================================== */

app.get("/api/bookings/:id/voucher", (req, res) => {
  const db = readDb();
  const booking = (db.bookings || []).find((b) => b.id === req.params.id);
  if (!booking) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }

  const voucherNum = `3M-VCH-${booking.id.replace(/^3M-RES-/, "")}`;
  const confirmedEntry = (booking.statusHistory || []).find((s) => ["Confirmée", "Confirmed"].includes(s.status));
  const confirmedAt = confirmedEntry ? confirmedEntry.changedAt : booking.updatedAt || booking.createdAt;
  const isConfirmed = ["Confirmée", "Confirmed", "Prêt pour départ", "En cours", "Terminée"].includes(booking.status);

  const qrPayload = JSON.stringify({
    voucher: voucherNum,
    bookingId: booking.id,
    client: booking.clientName,
    phone: booking.phone,
    vehicle: booking.carName,
    dates: `${booking.pickTime} -> ${booking.dropTime || booking.pickTime}`,
    status: booking.status,
    verified: isConfirmed
  });

  res.json({
    voucherNumber: voucherNum,
    bookingId: booking.id,
    clientName: booking.clientName,
    phone: booking.phone,
    email: booking.email || "",
    carName: booking.carName,
    carCategory: booking.rentalType || "Véhicule VIP Prestige",
    pickupLocation: booking.pickUp || "Agence Omnisports, Yaoundé",
    dropoffLocation: booking.dropOff || booking.pickUp || "Agence Omnisports, Yaoundé",
    pickTime: booking.pickTime,
    dropTime: booking.dropTime || booking.pickTime,
    days: booking.days || 1,
    totalPrice: booking.totalPrice,
    paidAmount: booking.paidAmount || 0,
    balance: booking.balance !== undefined ? booking.balance : (Number(booking.totalPrice) || 0) - (Number(booking.paidAmount) || 0),
    paymentStatus: booking.paymentStatus || (booking.paidAmount >= booking.totalPrice ? "Payée" : "En attente"),
    status: booking.status,
    isConfirmed,
    confirmedAt,
    qrPayload,
    emergencyConcierge: "+237 690 00 00 00",
    terms: "Présenter une pièce d'identité valide (CNI ou Passeport) et l'original de ce voucher lors de la mise à disposition du véhicule."
  });
});

/* ==========================================================================
   HANDOVER & VEHICLE RETURN INSPECTIONS (PHASE F / G)
   ========================================================================== */

app.post("/api/bookings/:id/handover", authenticateToken, (req, res) => {
  const { departureMileage, fuelLevel, chauffeurAssigned, notes } = req.body;
  const db = readDb();
  const index = (db.bookings || []).findIndex((b) => b.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }

  const booking = db.bookings[index];
  booking.handover = {
    departureMileage: departureMileage || "N/A",
    fuelLevel: fuelLevel || "100%",
    chauffeurAssigned: chauffeurAssigned || "Chauffeur VIP 3M",
    notes: notes || "Véhicule inspecté et remis propre",
    handedOverAt: new Date().toISOString(),
    inspector: req.user ? req.user.name || req.user.email : "Staff 3M"
  };

  const prev = booking.status;
  booking.status = "En cours";
  booking.statusHistory = booking.statusHistory || [];
  booking.statusHistory.push({
    status: "En cours",
    previousStatus: prev,
    changedAt: new Date().toISOString(),
    changedBy: req.user ? req.user.name : "Staff 3M",
    note: `Véhicule remis au client. Départ enregistré (Km départ: ${departureMileage || "N/A"}).`
  });

  if (booking.carName || booking.carId) {
    const carIdx = (db.cars || []).findIndex(
      (c) => (booking.carId && String(c.id) === String(booking.carId)) || (c.name && c.name.toLowerCase() === (booking.carName || "").toLowerCase())
    );
    if (carIdx !== -1) {
      db.cars[carIdx].status = "Loué";
    }
  }

  db.bookings[index] = booking;
  writeDb(db);

  logActivity(
    "DÉPART_VÉHICULE",
    `Mise à disposition du véhicule pour la réservation ${booking.id}`,
    req.user ? req.user.name : "Staff"
  );

  res.json({ success: true, booking });
});

app.post("/api/bookings/:id/return", authenticateToken, (req, res) => {
  const { returnMileage, fuelLevel, damageReport, depositReturned, notes } = req.body;
  const db = readDb();
  const index = (db.bookings || []).findIndex((b) => b.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }

  const booking = db.bookings[index];
  booking.returnInspection = {
    returnMileage: returnMileage || "N/A",
    fuelLevel: fuelLevel || "100%",
    damageReport: damageReport || "Aucun dommage",
    depositReturned: depositReturned !== undefined ? depositReturned : true,
    notes: notes || "Restitution conforme",
    returnedAt: new Date().toISOString(),
    inspector: req.user ? req.user.name || req.user.email : "Staff 3M"
  };

  const prev = booking.status;
  booking.status = "Terminée";
  booking.statusHistory = booking.statusHistory || [];
  booking.statusHistory.push({
    status: "Terminée",
    previousStatus: prev,
    changedAt: new Date().toISOString(),
    changedBy: req.user ? req.user.name : "Staff 3M",
    note: `Véhicule retourné et inspecté. Dossier clôturé (Km retour: ${returnMileage || "N/A"}).`
  });

  if (booking.carName || booking.carId) {
    const carIdx = (db.cars || []).findIndex(
      (c) => (booking.carId && String(c.id) === String(booking.carId)) || (c.name && c.name.toLowerCase() === (booking.carName || "").toLowerCase())
    );
    if (carIdx !== -1 && (db.cars[carIdx].status === "Loué" || db.cars[carIdx].status === "Réservé")) {
      db.cars[carIdx].status = "Disponible";
    }
  }

  db.bookings[index] = booking;
  writeDb(db);

  logActivity(
    "RETOUR_VÉHICULE",
    `Restitution du véhicule pour la réservation ${booking.id} - Clôture du dossier`,
    req.user ? req.user.name : "Staff"
  );

  res.json({ success: true, booking });
});

/* ==========================================================================
   CUSTOMERS / CLIENTS MANAGEMENT MODULE
   ========================================================================== */

app.get("/api/customers", authenticateToken, (req, res) => {
  const db = readDb();
  const customers = db.customers || [];
  const bookings = db.bookings || [];
  const payments = db.payments || [];
  const { search } = req.query;

  // Enrich customers with aggregated booking stats
  const enriched = customers.map((c) => {
    const custBookings = bookings.filter(
      (b) =>
        (b.phone && c.phone && b.phone === c.phone) ||
        (b.email && c.email && b.email.toLowerCase() === c.email.toLowerCase())
    );
    const totalSpent = custBookings
      .filter((b) => ["Confirmée", "Contrat préparé", "Payée", "En cours", "Terminée"].includes(b.status))
      .reduce((sum, b) => sum + (Number(b.totalPrice) || 0), 0);

    return {
      ...c,
      totalBookings: custBookings.length,
      totalSpent,
      bookings: custBookings.slice(0, 5)
    };
  });

  if (search) {
    const q = search.toLowerCase();
    return res.json(
      enriched.filter(
        (c) =>
          (c.name && c.name.toLowerCase().includes(q)) ||
          (c.phone && c.phone.includes(q)) ||
          (c.email && c.email.toLowerCase().includes(q)) ||
          (c.city && c.city.toLowerCase().includes(q))
      )
    );
  }

  res.json(enriched);
});

app.get("/api/customers/:id", authenticateToken, (req, res) => {
  const db = readDb();
  const customer = (db.customers || []).find((c) => c.id === req.params.id);
  if (!customer) {
    return res.status(404).json({ error: "Client introuvable." });
  }
  const custBookings = (db.bookings || []).filter(
    (b) =>
      (b.phone && customer.phone && b.phone === customer.phone) ||
      (b.email && customer.email && b.email.toLowerCase() === customer.email.toLowerCase())
  );
  res.json({ ...customer, allBookings: custBookings });
});

app.post("/api/customers", authenticateToken, (req, res) => {
  const db = readDb();
  const newCust = {
    id: `CUST-${Date.now()}`,
    name: req.body.name || "Nouveau Client",
    phone: req.body.phone || "",
    whatsapp: req.body.whatsapp || req.body.phone || "",
    email: req.body.email || "",
    address: req.body.address || "",
    city: req.body.city || "Yaoundé",
    zipcode: req.body.zipcode || "",
    age: req.body.age || "",
    marketingConsent: Boolean(req.body.marketingConsent),
    createdAt: new Date().toISOString(),
    status: req.body.status || "Actif",
    notes: req.body.notes || ""
  };
  db.customers = db.customers || [];
  db.customers.unshift(newCust);
  writeDb(db);
  res.status(201).json(newCust);
});

app.put("/api/customers/:id", authenticateToken, (req, res) => {
  const db = readDb();
  const index = (db.customers || []).findIndex((c) => c.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Client introuvable." });
  }
  db.customers[index] = { ...db.customers[index], ...req.body, id: req.params.id };
  writeDb(db);
  res.json(db.customers[index]);
});

app.delete("/api/customers/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.customers = (db.customers || []).filter((c) => c.id !== req.params.id);
  writeDb(db);
  res.json({ success: true, message: "Client supprimé." });
});

/* ==========================================================================
   PAYMENTS MANAGEMENT MODULE
   ========================================================================== */

app.get("/api/payments", authenticateToken, (req, res) => {
  const db = readDb();
  let payments = db.payments || [];
  const { bookingId, method, status } = req.query;

  if (bookingId) {
    payments = payments.filter((p) => p.bookingId === bookingId);
  }
  if (method) {
    payments = payments.filter((p) => p.method === method);
  }
  if (status) {
    payments = payments.filter((p) => p.status === status);
  }
  res.json(payments);
});

app.post("/api/payments", authenticateToken, (req, res) => {
  const { bookingId, amount, method, reference, note } = req.body;
  if (!bookingId || !amount) {
    return res.status(400).json({ error: "La réservation et le montant sont requis." });
  }

  const db = readDb();
  const bIndex = (db.bookings || []).findIndex((b) => b.id === bookingId);
  if (bIndex === -1) {
    return res.status(404).json({ error: "Réservation liée introuvable." });
  }

  const booking = db.bookings[bIndex];
  const paidNum = Number(amount) || 0;

  const newPayment = {
    id: `PAY-${Date.now()}-${Math.floor(Math.random() * 1000)}`,
    bookingId,
    clientName: booking.clientName,
    amount: paidNum,
    method: method || "Espèces", // Espèces, MTN Mobile Money, Orange Money, Virement bancaire
    reference: reference || `REF-${Date.now().toString().slice(-6)}`,
    status: "Confirmé",
    note: note || "",
    recordedBy: req.user ? req.user.name || req.user.email : "Admin",
    createdAt: new Date().toISOString()
  };

  db.payments = db.payments || [];
  db.payments.unshift(newPayment);

  // Update booking paidAmount and balance
  booking.paidAmount = (Number(booking.paidAmount) || 0) + paidNum;
  booking.balance = Math.max(0, (Number(booking.totalPrice) || 0) - booking.paidAmount);
  if (booking.balance === 0) {
    booking.paymentStatus = "Payée";
  } else if (booking.paidAmount > 0) {
    booking.paymentStatus = "Acompte versé";
  }

  db.bookings[bIndex] = booking;
  writeDb(db);

  logActivity(
    "PAIEMENT_ENREGISTRÉ",
    `Paiement de ${paidNum.toLocaleString("fr-FR")} FCFA enregistré pour ${booking.id} (${method})`,
    req.user ? req.user.name : "Admin"
  );

  res.status(201).json({ payment: newPayment, booking });
});

/* ==========================================================================
   RENTAL CONTRACTS MODULE
   ========================================================================== */

app.get("/api/contracts", authenticateToken, (req, res) => {
  const db = readDb();
  res.json(db.contracts || []);
});

app.post("/api/contracts", authenticateToken, (req, res) => {
  const { bookingId, clauses, driverAssigned, securityDeposit } = req.body;
  if (!bookingId) {
    return res.status(400).json({ error: "L'identifiant de réservation est requis." });
  }

  const db = readDb();
  const booking = (db.bookings || []).find((b) => b.id === bookingId);
  if (!booking) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }

  const count = (db.contracts || []).length + 1;
  const contractNumber = `3M-CTR-${new Date().getFullYear()}-${String(count).padStart(3, "0")}`;

  const newContract = {
    id: `CTR-${Date.now()}`,
    contractNumber,
    bookingId,
    clientName: booking.clientName,
    clientPhone: booking.phone,
    carName: booking.carName,
    pickUp: booking.pickUp,
    dropOff: booking.dropOff,
    pickTime: booking.pickTime,
    dropTime: booking.dropTime,
    totalPrice: booking.totalPrice,
    securityDeposit: securityDeposit || 100000,
    driverAssigned: driverAssigned || booking.assignedDriverId || "Chauffeur professionnel 3M",
    clauses: clauses || "Véhicule mis à disposition avec plein carburant de départ. Restitution dans l'état de mise à disposition.",
    status: "Établi",
    generatedAt: new Date().toISOString()
  };

  db.contracts = db.contracts || [];
  db.contracts.unshift(newContract);

  // Update booking contract reference
  const bIndex = db.bookings.findIndex((b) => b.id === bookingId);
  if (bIndex !== -1) {
    db.bookings[bIndex].contractId = newContract.id;
    db.bookings[bIndex].contractNumber = contractNumber;
    if (db.bookings[bIndex].status === "Confirmée") {
      db.bookings[bIndex].status = "Contrat préparé";
    }
  }

  writeDb(db);

  logActivity(
    "CONTRAT_GÉNÉRÉ",
    `Contrat de location ${contractNumber} créé pour ${booking.clientName} (${booking.id})`,
    req.user ? req.user.name : "Admin"
  );

  res.status(201).json(newContract);
});

/* ==========================================================================
   DRIVERS / TEAM MANAGEMENT MODULE
   ========================================================================== */

app.get("/api/drivers", authenticateToken, (req, res) => {
  const db = readDb();
  res.json(db.drivers || []);
});

app.post("/api/drivers", authenticateToken, (req, res) => {
  const { name, phone, licenseNumber, experienceYears, status } = req.body;
  if (!name || !phone) {
    return res.status(400).json({ error: "Nom et téléphone du chauffeur requis." });
  }
  const db = readDb();
  const newDriver = {
    id: `DRV-${Date.now()}`,
    name: name.trim(),
    phone: phone.trim(),
    licenseNumber: licenseNumber || "B-CM-2022-X",
    experienceYears: Number(experienceYears) || 5,
    status: status || "Disponible", // Disponible, En mission, Repos
    photo: req.body.photo || "",
    rating: 5.0,
    createdAt: new Date().toISOString()
  };
  db.drivers = db.drivers || [];
  db.drivers.unshift(newDriver);
  writeDb(db);
  res.status(201).json(newDriver);
});

app.put("/api/drivers/:id", authenticateToken, (req, res) => {
  const db = readDb();
  const index = (db.drivers || []).findIndex((d) => d.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Chauffeur introuvable." });
  }
  db.drivers[index] = { ...db.drivers[index], ...req.body, id: req.params.id };
  writeDb(db);
  res.json(db.drivers[index]);
});

app.delete("/api/drivers/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.drivers = (db.drivers || []).filter((d) => d.id !== req.params.id);
  writeDb(db);
  res.json({ success: true, message: "Chauffeur supprimé." });
});

/* ==========================================================================
   AVIS CLIENTS : note globale de l'expérience (stockée côté Flask / SQLite)
   ========================================================================== */

function callFlaskInternal(method, pathWithQuery, payload) {
  return new Promise((resolve) => {
    const http = require(FLASK_URL.protocol === "https:" ? "https" : "http");
    const body = payload ? JSON.stringify(payload) : null;
    const headers = { Accept: "application/json" };
    if (body) {
      headers["Content-Type"] = "application/json";
      headers["Content-Length"] = Buffer.byteLength(body);
    }
    if (process.env.INTERNAL_API_TOKEN) headers["X-Internal-Token"] = process.env.INTERNAL_API_TOKEN;
    const r = http.request(
      { hostname: FLASK_URL.hostname, port: FLASK_URL.port || (FLASK_URL.protocol === "https:" ? 443 : 80), path: pathWithQuery, method, headers, timeout: 8000 },
      (resp) => {
        let data = "";
        resp.on("data", (c) => (data += c));
        resp.on("end", () => {
          let json = {};
          try { json = JSON.parse(data || "{}"); } catch (_) { json = { error: "Réponse invalide du serveur." }; }
          resolve({ status: resp.statusCode, json });
        });
      }
    );
    r.on("error", (err) => {
      console.error(`[avis] Flask injoignable (${FLASK_URL.origin}): ${err.message}`);
      resolve({ status: 503, json: { error: "Service momentanément indisponible, réessayez dans un instant." } });
    });
    r.on("timeout", () => r.destroy(new Error("délai dépassé")));
    if (body) r.write(body);
    r.end();
  });
}

/* ── Réservation avec chauffeur : lieux, estimation et demande (logique et stockage côté Flask) ── */
const rentalHits = new Map();   // limite simple : 20 envois par adresse et par heure
function tooMany(req) {
  const key = req.headers["x-forwarded-for"] || req.socket.remoteAddress || "?";
  const now = Date.now();
  const hits = (rentalHits.get(key) || []).filter((t) => now - t < 3600000);
  hits.push(now);
  rentalHits.set(key, hits);
  return hits.length > 20;
}

app.get("/api/rental/options", async (req, res) => {
  const { status, json } = await callFlaskInternal("GET", "/api/internal/rental/options");
  res.status(status).json(json);
});

app.post("/api/rental/quote", async (req, res) => {
  const { status, json } = await callFlaskInternal("POST", "/api/internal/rental/quote", req.body || {});
  res.status(status).json(json);
});

app.post("/api/rental/suggest-neighbourhood", async (req, res) => {
  if (tooMany(req)) return res.status(429).json({ error: "Trop de demandes, réessayez plus tard." });
  const { status, json } = await callFlaskInternal("POST", "/api/internal/rental/suggest-neighbourhood", req.body || {});
  res.status(status).json(json);
});

app.post("/api/rental/request", async (req, res) => {
  if (tooMany(req)) return res.status(429).json({ error: "Trop de demandes, réessayez plus tard ou écrivez-nous sur WhatsApp." });
  const body = req.body || {};
  const { status, json } = await callFlaskInternal("POST", "/api/internal/rental/request", body);
  if (status === 201 && json.summary) {
    // La demande apparaît dans la discussion du client ET dans ses réservations (db.bookings)
    const db = readDb();
    db.bookings = db.bookings || [];
    const now = new Date().toISOString();
    const depDate = String(body.departureAt || "").slice(0, 10) || now.slice(0, 10);
    const retDate = String(body.returnAt || "").slice(0, 10) || depDate;
    const summaryFirstLine = String(json.summary || "").split("\n")[0] || "";
    const existingIdx = db.bookings.findIndex((b) => b.id === json.reference);
    if (existingIdx === -1) {
      db.bookings.unshift({
        id: json.reference || `3M-RES-${Date.now().toString().slice(-5)}`,
        accountNumber: String(body.accountNumber || body.clientId || ""),
        clientName: String(body.name || "Client 3M VIP").slice(0, 120),
        customerName: String(body.name || "Client 3M VIP").slice(0, 120),
        phone: String(body.phone || "").slice(0, 40),
        customerPhone: String(body.phone || "").slice(0, 40),
        email: String(body.email || "").slice(0, 120),
        customerEmail: String(body.email || "").slice(0, 120),
        carName: String(body.vehicleName || summaryFirstLine || "Véhicule VIP 3M").slice(0, 120),
        pickUp: String(body.pickupNeighbourhoodText || body.pickupAddress || "Yaoundé").slice(0, 160),
        dropOff: String(body.destinationNeighbourhoodText || body.destinationAddress || body.pickupNeighbourhoodText || "Yaoundé").slice(0, 160),
        pickTime: depDate,
        dropTime: retDate,
        totalPrice: Number(json.estimate) || 0,
        notes: String(body.notes || "").slice(0, 500),
        status: "Demande reçue",
        source: "Réserver un Véhicule (Accueil)",
        createdAt: now
      });
    }
    const thread = appendClientChatMessage(db, {
      clientId: body.clientId, guestId: body.guestId, name: String(body.name || "").slice(0, 120),
      phone: String(body.phone || "").slice(0, 40), email: String(body.email || "").slice(0, 120),
      text: json.summary, source: "rental_request"
    });
    if (writeDb(db)) {
      notifyAdminOfClientMessage({
        kind: "booking", name: body.name, phone: body.phone, email: body.email, text: json.summary,
        ref: json.reference, threadId: thread.id, accountNumber: String(body.clientId || "")
      });
    }
  }
  res.status(status).json(json);
});

/* ═══════════════════════════════════════════════════════════════════════════
   AUTOMATIC RESERVATION EXPIRY DETECTION & COMPLETION / REVIEW WORKFLOW
   ═══════════════════════════════════════════════════════════════════════════ */
const ACTIVE_EXPIRABLE_STATUSES = new Set([
  "demande reçue",
  "confirmée",
  "confirmed",
  "en cours",
  "in progress",
  "programmée",
  "scheduled",
  "pending"
]);

function parseBookingEndMs(booking) {
  const raw = String(booking?.dropTime || booking?.pickTime || "").trim();
  if (!raw) return null;
  // Date-only (YYYY-MM-DD): expires at end of that day in Africa/Douala (UTC+1)
  if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) {
    const ms = Date.parse(`${raw}T23:59:59+01:00`);
    return Number.isNaN(ms) ? null : ms;
  }
  // ISO datetime without timezone: treat as Africa/Douala (UTC+1)
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(raw)) {
    const ms = Date.parse(`${raw.length === 16 ? raw + ":00" : raw}+01:00`);
    return Number.isNaN(ms) ? null : ms;
  }
  const ms = Date.parse(raw);
  return Number.isNaN(ms) ? null : ms;
}

function scanExpiredReservations(dbIn = null) {
  const ownDb = !dbIn;
  const db = dbIn || readDb();
  if (!db || !Array.isArray(db.bookings)) return 0;
  const nowMs = Date.now();
  const nowIso = new Date(nowMs).toISOString();
  let changed = 0;

  db.chats = db.chats || [];
  db.bookings.forEach((b) => {
    if (!b || !b.id) return;
    const st = String(b.status || "").trim().toLowerCase();
    // Never auto-complete; never touch cancelled, completed, disputed, or already pending completion
    if (!ACTIVE_EXPIRABLE_STATUSES.has(st)) return;
    const endMs = parseBookingEndMs(b);
    if (!endMs || endMs >= nowMs) return;

    b.status = "En attente de clôture";
    b.completionStatus = "pending_completion";
    b.expiredDetectedAt = b.expiredDetectedAt || nowIso;
    b.updatedAt = nowIso;
    changed += 1;

    // Send in-app client notification ONCE (idempotent — no duplicates)
    if (!b.completionNotifiedAt) {
      b.completionNotifiedAt = nowIso;
      const cid = b.accountNumber || b.clientId || "";
      if (cid) {
        const cleanCid = normalizeChatId(cid);
        let chat = db.chats.find(
          (c) => normalizeChatId(c.id) === cleanCid || normalizeChatId(c.clientId) === cleanCid
        );
        if (!chat) {
          chat = {
            id: cleanCid,
            clientId: cid,
            clientName: b.clientName || b.customerName || "Client VIP 3M",
            clientPhone: b.phone || b.customerPhone || "",
            clientEmail: b.email || b.customerEmail || "",
            unreadAdmin: 0,
            unreadClient: 0,
            createdAt: nowIso,
            lastMessageAt: nowIso,
            lastMessage: "",
            messages: []
          };
          db.chats.unshift(chat);
        }
        appendClientNotification(chat, {
          msgId: `completion-${b.id}`,
          orderId: b.id,
          title: "Votre réservation est-elle terminée ?",
          message: `La date de fin de votre réservation #${b.id} (${b.carName || "Véhicule"}) est passée. Confirmez sa clôture et notez votre trajet.`,
          senderName: "Conciergerie 3M",
          type: "completion_prompt",
          createdAt: nowIso
        });
      }
    }
  });

  if (changed > 0 && ownDb) {
    writeDb(db);
  }
  return changed;
}

// Run scheduled backend check on startup and every 60 seconds
setTimeout(() => { try { scanExpiredReservations(); } catch (_) {} }, 2500);
setInterval(() => { try { scanExpiredReservations(); } catch (_) {} }, 60 * 1000);

// Client profile orders: list & modify client reservations
app.get("/api/clients/orders", (req, res) => {
  const acct = String(req.query.accountNumber || "").trim().toLowerCase();
  const email = String(req.query.email || "").trim().toLowerCase();
  const phone = String(req.query.phone || "").replace(/\D/g, "");
  const phoneTail = phone.length >= 8 ? phone.slice(-8) : "";
  if (!acct && !email && !phoneTail) {
    return res.json({ orders: [] });
  }
  const db = readDb();
  if (scanExpiredReservations(db) > 0) {
    writeDb(db);
  }
  const orders = (db.bookings || []).filter((b) => {
    const bAcct = String(b.accountNumber || "").trim().toLowerCase();
    const bEmail = String(b.email || b.customerEmail || "").trim().toLowerCase();
    const bPhone = String(b.phone || b.customerPhone || "").replace(/\D/g, "");
    const bTail = bPhone.length >= 8 ? bPhone.slice(-8) : "";
    return (
      (acct && bAcct && bAcct === acct) ||
      (email && bEmail && bEmail === email) ||
      (phoneTail && bTail && bTail === phoneTail)
    );
  });
  res.json({ orders });
});

app.post("/api/clients/orders/:id/completion-response", (req, res) => {
  const orderId = String(req.params.id || "").trim();
  const body = req.body || {};
  const response = String(body.response || "").trim().toLowerCase();
  const issueNote = String(body.issueNote || "").trim().slice(0, 600);
  if (!["completed", "not_yet"].includes(response)) {
    return res.status(400).json({ error: "Réponse invalide (completed ou not_yet requis)." });
  }

  const db = readDb();
  db.bookings = db.bookings || [];
  let idx = db.bookings.findIndex((b) => String(b.id) === orderId);
  const now = new Date().toISOString();

  // If booking only existed in local CRM store before, upsert minimal record so confirmation persists
  if (idx === -1 && body.orderSnapshot && typeof body.orderSnapshot === "object") {
    const snap = body.orderSnapshot;
    db.bookings.unshift({
      id: orderId,
      accountNumber: String(snap.accountNumber || body.accountNumber || ""),
      clientName: String(snap.clientName || body.clientName || "Client 3M VIP").slice(0, 120),
      customerName: String(snap.clientName || body.clientName || "Client 3M VIP").slice(0, 120),
      phone: String(snap.phone || body.phone || "").slice(0, 40),
      email: String(snap.email || body.email || "").slice(0, 120),
      carName: String(snap.carName || "Véhicule VIP 3M").slice(0, 120),
      pickUp: String(snap.pickUp || "Yaoundé").slice(0, 160),
      dropOff: String(snap.dropOff || "Yaoundé").slice(0, 160),
      pickTime: String(snap.pickTime || "").slice(0, 20),
      dropTime: String(snap.dropTime || "").slice(0, 20),
      status: "En attente de clôture",
      createdAt: snap.createdAt || now
    });
    idx = 0;
  }

  if (idx === -1) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }

  const order = db.bookings[idx];
  const curStatus = String(order.status || "").toLowerCase();
  if (curStatus.includes("annul") || curStatus.includes("cancel")) {
    return res.status(400).json({ error: "Une réservation annulée ne peut pas être clôturée." });
  }

  if (response === "completed") {
    order.status = "Terminée";
    order.completionStatus = "completed";
    order.completedAt = order.completedAt || now;
    order.completedBy = "client";
    order.updatedAt = now;
  } else {
    order.status = "En attente de clôture";
    order.completionStatus = "not_yet_completed";
    order.notCompletedReportedAt = now;
    if (issueNote) order.issueNote = issueNote;
    order.updatedAt = now;
    if (issueNote) {
      appendClientChatMessage(db, {
        clientId: order.accountNumber || body.accountNumber,
        name: order.clientName || body.clientName,
        phone: order.phone || body.phone,
        email: order.email || body.email,
        text: `⏳ Réservation #${orderId} (${order.carName}) non terminée — Message client : ${issueNote}`,
        source: "completion_issue"
      });
    }
  }

  writeDb(db);
  res.json({ success: true, order, eligibleForReview: order.status === "Terminée" && !order.review });
});

app.post("/api/clients/orders/:id/review", (req, res) => {
  const orderId = String(req.params.id || "").trim();
  const body = req.body || {};
  const rating = Number(body.rating);
  const comment = String(body.comment || "").trim().slice(0, 1000);

  if (!Number.isInteger(rating) || rating < 1 || rating > 5) {
    return res.status(400).json({ error: "Veuillez attribuer une note entre 1 et 5 étoiles." });
  }

  const db = readDb();
  db.bookings = db.bookings || [];
  db.reviews = db.reviews || [];
  const idx = db.bookings.findIndex((b) => String(b.id) === orderId);
  if (idx === -1) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }

  const order = db.bookings[idx];
  const curStatus = String(order.status || "").toLowerCase();
  if (curStatus.includes("annul") || curStatus.includes("cancel")) {
    return res.status(400).json({ error: "Impossible d'évaluer une réservation annulée." });
  }
  if (order.review) {
    return res.status(409).json({ error: "Vous avez déjà évalué cette réservation." });
  }
  const eligible =
    curStatus.includes("termin") ||
    curStatus.includes("complet") ||
    curStatus.includes("clôture") ||
    curStatus.includes("cloture") ||
    curStatus.includes("pending completion");
  if (!eligible) {
    return res.status(400).json({ error: "Cette réservation n'est pas encore éligible à une évaluation." });
  }

  const now = new Date().toISOString();
  order.status = "Terminée";
  order.completionStatus = "completed";
  order.completedAt = order.completedAt || now;
  order.review = {
    rating,
    comment,
    submittedAt: now,
    reviewerName: order.clientName || body.clientName || "Client 3M VIP"
  };
  order.updatedAt = now;

  // Store in db.reviews linked to the specific reservation for Admin inspection
  db.reviews.unshift({
    id: `REV-${Date.now().toString().slice(-6)}`,
    bookingId: order.id,
    accountNumber: order.accountNumber || "",
    clientName: order.clientName || "Client 3M VIP",
    carName: order.carName || "",
    rating,
    comment,
    createdAt: now
  });

  // Notify admin in chat thread
  const stars = "★".repeat(rating) + "☆".repeat(5 - rating);
  appendClientChatMessage(db, {
    clientId: order.accountNumber || body.accountNumber,
    name: order.clientName || body.clientName,
    phone: order.phone || body.phone,
    email: order.email || body.email,
    text: `⭐ Avis soumis pour la réservation #${orderId} (${order.carName}) : ${stars} (${rating}/5)${comment ? `\n« ${comment} »` : ""}`,
    source: "trip_review"
  });

  writeDb(db);
  const revEmail = order.clientEmail || order.email || body.email || "";
  if (revEmail) {
    emitBusinessNotificationEvent({
      event_type: "review_submitted",
      email: revEmail,
      reference: order.refCode || order.id,
      idempotency_key: `trip_review:${order.id}`,
      preferences: getClientNotificationPrefs(db, revEmail),
      data: {
        name: order.clientName || body.clientName || "Client VIP",
        reference: order.refCode || order.id,
        vehicle: order.carName || "Véhicule VIP",
        status: `${rating}/5 ★`,
        message_excerpt: comment || "Merci pour votre confiance !",
      },
    });
  }
  res.status(201).json({ success: true, order, review: order.review });
});

app.get("/api/admin/reservation-reviews", authenticateToken, (req, res) => {
  const db = readDb();
  const bookings = (db.bookings || []).map((b) => ({
    id: b.id,
    clientName: b.clientName || b.customerName,
    carName: b.carName,
    pickTime: b.pickTime,
    dropTime: b.dropTime,
    status: b.status,
    completionStatus: b.completionStatus || null,
    completedAt: b.completedAt || null,
    review: b.review || null
  }));
  res.json({ bookings, reviews: db.reviews || [] });
});

app.put("/api/clients/orders/:id", (req, res) => {
  const orderId = String(req.params.id || "").trim();
  const body = req.body || {};
  if (!orderId) return res.status(400).json({ error: "Identifiant de réservation requis." });
  const db = readDb();
  db.bookings = db.bookings || [];
  let idx = db.bookings.findIndex((b) => String(b.id) === orderId);
  const now = new Date().toISOString();
  if (idx === -1) {
    db.bookings.unshift({
      id: orderId,
      accountNumber: String(body.accountNumber || ""),
      clientName: String(body.clientName || "Client 3M VIP").slice(0, 120),
      customerName: String(body.clientName || "Client 3M VIP").slice(0, 120),
      phone: String(body.phone || "").slice(0, 40),
      customerPhone: String(body.phone || "").slice(0, 40),
      email: String(body.email || "").slice(0, 120),
      customerEmail: String(body.email || "").slice(0, 120),
      carName: String(body.carName || "Véhicule VIP 3M").slice(0, 120),
      pickUp: String(body.pickUp || "Yaoundé").slice(0, 160),
      dropOff: String(body.dropOff || body.pickUp || "Yaoundé").slice(0, 160),
      pickTime: String(body.pickTime || "").slice(0, 20),
      dropTime: String(body.dropTime || "").slice(0, 20),
      days: Number(body.days) || 1,
      notes: String(body.notes || "").slice(0, 500),
      status: String(body.status || "Demande reçue").slice(0, 40),
      createdAt: now,
      updatedAt: now
    });
    idx = 0;
  } else {
    const cur = db.bookings[idx];
    const nextDrop = body.dropTime !== undefined ? String(body.dropTime).slice(0, 20) : cur.dropTime;
    const nextEndMs = parseBookingEndMs({ dropTime: nextDrop, pickTime: body.pickTime || cur.pickTime });
    // If reservation was extended into the future while pending completion, reopen it cleanly
    const wasExtended =
      String(cur.status || "").toLowerCase().includes("clôture") &&
      nextEndMs &&
      nextEndMs > Date.now() &&
      body.status === undefined;
    const nextStatusStr = body.status !== undefined ? String(body.status).slice(0, 40) : cur.status;
    const isNowCancelled = /annul|cancel/i.test(String(nextStatusStr || ""));
    db.bookings[idx] = {
      ...cur,
      ...(body.carName !== undefined ? { carName: String(body.carName).slice(0, 120) } : {}),
      ...(body.pickUp !== undefined ? { pickUp: String(body.pickUp).slice(0, 160) } : {}),
      ...(body.dropOff !== undefined ? { dropOff: String(body.dropOff).slice(0, 160) } : {}),
      ...(body.pickTime !== undefined ? { pickTime: String(body.pickTime).slice(0, 20) } : {}),
      ...(body.dropTime !== undefined ? { dropTime: nextDrop } : {}),
      ...(body.days !== undefined ? { days: Number(body.days) || 1 } : {}),
      ...(body.notes !== undefined ? { notes: String(body.notes).slice(0, 500) } : {}),
      ...(body.status !== undefined ? { status: nextStatusStr } : {}),
      ...(isNowCancelled ? { completionStatus: "cancelled", cancelledAt: cur.cancelledAt || now } : {}),
      ...(wasExtended && !isNowCancelled ? { status: "Confirmée", completionStatus: "extended", completionNotifiedAt: null } : {}),
      updatedAt: now
    };
  }
  const updated = db.bookings[idx];
  // Notify in existing client chat thread if the client modified the reservation
  if (body.status !== "Annulée" && (body.carName || body.pickUp || body.pickTime)) {
    const summaryMsg = `✏️ Modification de la réservation #${orderId} :\n• Véhicule : ${updated.carName}\n• Trajet : ${updated.pickUp} → ${updated.dropOff}\n• Dates : ${updated.pickTime || "—"} au ${updated.dropTime || "—"}${updated.notes ? `\n• Notes : ${updated.notes}` : ""}`;
    appendClientChatMessage(db, {
      clientId: updated.accountNumber || body.accountNumber,
      name: updated.clientName || body.clientName,
      phone: updated.phone || body.phone,
      email: updated.email || body.email,
      text: summaryMsg,
      source: "order_modified"
    });
  }
  writeDb(db);
  res.json({ success: true, order: updated });
});

app.get("/api/experience-rating", async (req, res) => {
  const qs = new URLSearchParams({
    account: String(req.query.account || ""),
    phone: String(req.query.phone || ""),
    email: String(req.query.email || "")
  }).toString();
  const { status, json } = await callFlaskInternal("GET", `/api/internal/experience-rating?${qs}`);
  res.status(status).json(json);
});

app.post("/api/experience-rating", async (req, res) => {
  const b = req.body || {};
  const { status, json } = await callFlaskInternal("POST", "/api/internal/experience-rating", {
    accountNumber: b.accountNumber,
    name: b.name,
    phone: b.phone,
    email: b.email,
    rating: b.rating,
    comment: b.comment
  });
  res.status(status).json(json);
});

/* ==========================================================================
   REVIEWS & TESTIMONIALS MODULE
   ========================================================================== */

app.get("/api/reviews", (req, res) => {
  const db = readDb();
  res.json(db.reviews || []);
});

app.post("/api/reviews", (req, res) => {
  const { name, location, comment, rating, serviceType } = req.body;
  if (!name || !comment) {
    return res.status(400).json({ error: "Nom et avis requis." });
  }
  const db = readDb();
  const newRev = {
    id: `REV-${Date.now()}`,
    name: name.trim(),
    location: location || "Yaoundé",
    serviceType: serviceType || "Location de Véhicule VIP",
    comment: comment.trim(),
    rating: Number(rating) || 5,
    status: "En attente", // En attente, Approuvé, Rejeté
    createdAt: new Date().toISOString()
  };
  db.reviews = db.reviews || [];
  db.reviews.unshift(newRev);
  writeDb(db);
  res.status(201).json(newRev);
});

app.put("/api/reviews/:id/status", authenticateToken, (req, res) => {
  const { status } = req.body;
  const db = readDb();
  const index = (db.reviews || []).findIndex((r) => r.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Avis introuvable." });
  }
  db.reviews[index].status = status;
  writeDb(db);
  res.json(db.reviews[index]);
});

app.delete("/api/reviews/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.reviews = (db.reviews || []).filter((r) => r.id !== req.params.id);
  writeDb(db);
  res.json({ success: true, message: "Avis supprimé." });
});

/* ==========================================================================
   STAFF USERS & ROLES MODULE
   ========================================================================== */

app.get("/api/users", authenticateToken, (req, res) => {
  const db = readDb();
  const users = (db.users || []).map((u) => {
    const { password, ...rest } = u;
    return rest;
  });
  res.json(users);
});

app.post("/api/users", authenticateToken, (req, res) => {
  const { name, email, password, role } = req.body;
  if (!name || !email || !password) {
    return res.status(400).json({ error: "Nom, email et mot de passe requis." });
  }
  const db = readDb();
  const exists = (db.users || []).some((u) => u.email.toLowerCase() === email.toLowerCase());
  if (exists) {
    return res.status(400).json({ error: "Un utilisateur avec cet email existe déjà." });
  }
  const newUser = {
    id: `USR-${Date.now()}`,
    name: name.trim(),
    email: email.trim().toLowerCase(),
    password: password.trim(),
    role: role || "Gestionnaire Réservations", // Super Admin, Gestionnaire Réservations, Responsable Flotte, Comptable, Concierge
    active: true,
    createdAt: new Date().toISOString()
  };
  db.users = db.users || [];
  db.users.push(newUser);
  writeDb(db);
  const { password: _, ...clean } = newUser;
  res.status(201).json(clean);
});

app.put("/api/users/:id", authenticateToken, (req, res) => {
  const db = readDb();
  const index = (db.users || []).findIndex((u) => u.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Utilisateur introuvable." });
  }
  db.users[index] = { ...db.users[index], ...req.body, id: req.params.id };
  writeDb(db);
  const { password, ...clean } = db.users[index];
  res.json(clean);
});

app.delete("/api/users/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.users = (db.users || []).filter((u) => u.id !== req.params.id);
  writeDb(db);
  res.json({ success: true, message: "Utilisateur supprimé." });
});

/* ==========================================================================
   ACTIVITY LOGS AUDIT TRAIL
   ========================================================================== */

app.get("/api/activity-logs", authenticateToken, (req, res) => {
  const db = readDb();
  res.json(db.activity_logs || []);
});

/* ==========================================================================
   CONTACTS / INQUIRIES ROUTES
   ========================================================================== */

app.get("/api/contacts", authenticateToken, (req, res) => {
  const db = readDb();
  res.json(db.contacts || []);
});

app.post("/api/contacts", (req, res) => {
  const name = String(req.body.name || "").trim();
  const rawContact = String(req.body.contact || req.body.phone || req.body.email || "").trim();
  const message = String(req.body.message || "").trim();

  if (!name || !rawContact || !message) {
    return res.status(400).json({ error: "Veuillez renseigner votre nom, votre contact et votre demande." });
  }

  const isEmailContact = rawContact.includes("@");
  const phone = String(req.body.phone || (!isEmailContact ? rawContact : "")).trim();
  const email = String(req.body.email || (isEmailContact ? rawContact : "")).trim();
  const now = new Date().toISOString();

  const db = readDb();
  // Renvoi automatique depuis le navigateur : même requestId = déjà reçu, pas de doublon
  const requestId = String(req.body.requestId || "").slice(0, 64);
  if (requestId) {
    const already = (db.contacts || []).find((c) => c.requestId === requestId);
    if (already) return res.status(200).json({ ...already, duplicate: true });
  }
  const newContact = {
    id: `msg-${Date.now()}`,
    requestId: requestId || undefined,
    name,
    contact: rawContact,
    phone,
    email,
    message,
    status: "Nouveau",
    createdAt: now
  };

  db.contacts = db.contacts || [];
  db.contacts.unshift(newContact);

  // Route the contact form submission directly into the Concierge Chat inbox (/admin/chats)
  db.chats = db.chats || [];
  const rawClientId = String(
    req.body.clientId || req.body.guestId || normalizeChatId(email || phone || `CONTACT-${Date.now()}`)
  ).trim();
  const cleanId = normalizeChatId(rawClientId);
  const formattedText =
    `📩 Demande via le formulaire de contact\n` +
    `• Nom : ${name}\n` +
    (phone ? `• Téléphone / WhatsApp : ${phone}\n` : "") +
    (email ? `• Email : ${email}\n` : "") +
    `• Demande : ${message}`;

  const chatMsg = {
    id: `msg-${Date.now()}-${Math.floor(Math.random() * 1000)}`,
    sender: "client",
    senderName: name,
    source: "contact_form",
    text: formattedText,
    timestamp: now
  };

  let chatIndex = findChatIndex(db, rawClientId, { guestId: req.body.guestId, email, phone }).index;
  let thread;
  if (chatIndex === -1) {
    thread = {
      id: cleanId,
      clientId: rawClientId,
      clientName: name,
      clientPhone: phone,
      clientEmail: email,
      clientCity: "Yaoundé",
      unreadAdmin: 1,
      unreadClient: 0,
      createdAt: now,
      lastMessageAt: now,
      lastMessage: formattedText,
      messages: [chatMsg]
    };
    db.chats.unshift(thread);
  } else {
    thread = db.chats[chatIndex];
    thread.messages = thread.messages || [];
    thread.messages.push(chatMsg);
    thread.clientName = name || thread.clientName;
    if (phone) thread.clientPhone = phone;
    if (email) thread.clientEmail = email;
    if (!thread.clientCity) thread.clientCity = "Yaoundé";
    thread.lastMessage = formattedText;
    thread.lastMessageAt = now;
    thread.unreadAdmin = (thread.unreadAdmin || 0) + 1;
    // Move active thread to top of Concierge list
    db.chats.splice(chatIndex, 1);
    db.chats.unshift(thread);
  }

  // Upsert / complete customer profile in db.customers so phone & email appear on chat profile
  db.customers = db.customers || [];
  const emailLow = email.toLowerCase();
  const phoneDigits = phone.replace(/\D/g, "");
  const phoneTail = phoneDigits.length >= 8 ? phoneDigits.slice(-8) : "";
  const custIdx = db.customers.findIndex((c) => {
    const cId = normalizeChatId(c.accountNumber || c.id || "");
    const cEmail = String(c.email || "").trim().toLowerCase();
    const cDigits = String(c.phone || "").replace(/\D/g, "");
    const cTail = cDigits.length >= 8 ? cDigits.slice(-8) : "";
    return (
      (cleanId && cId === cleanId) ||
      (emailLow && cEmail && cEmail === emailLow) ||
      (phoneTail && cTail && cTail === phoneTail)
    );
  });
  if (custIdx >= 0) {
    const cur = db.customers[custIdx];
    if (name && (!cur.name || cur.name.startsWith("Client"))) cur.name = name;
    if (phone) cur.phone = phone;
    if (email) cur.email = email;
    cur.updatedAt = now;
  } else {
    db.customers.unshift({
      id: `CUST-${Date.now().toString().slice(-6)}`,
      accountNumber: thread.clientId || cleanId,
      name,
      username: name,
      phone,
      email,
      city: "Yaoundé",
      status: "Actif VIP",
      createdAt: now,
      updatedAt: now
    });
  }

  if (!writeDb(db)) {
    return res.status(500).json({ error: "Message non enregistré, réessayez." });
  }
  notifyAdminOfClientMessage({
    kind: "contact",
    name,
    phone,
    email,
    text: message,
    ref: thread.id || cleanId,
    threadId: thread.id || cleanId,
    accountNumber: String(req.body.clientId || "")
  });
  res.status(201).json({ ...newContact, chatId: thread.id, clientId: thread.clientId });
});

app.delete("/api/contacts/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.contacts = (db.contacts || []).filter((c) => c.id !== req.params.id);
  writeDb(db);
  res.json({ success: true, message: "Message supprimé." });
});

/* ==========================================================================
   3M PERSONAL PRIVATE CHAT API (REAL-TIME CLIENT & ADMIN MESSAGING)
   ========================================================================== */

const chatTypingState = {};

function normalizeChatId(id) {
  if (!id) return "guest";
  return String(id).trim().replace(/[^a-zA-Z0-9_\-+@.]/g, "_");
}

/*
 * Retrouve LA conversation d'un client, quel que soit l'identifiant utilisé.
 * Identifiants acceptés : ceux que le navigateur possède réellement (n° de compte du client
 * connecté, identifiant invité de l'appareil). Jamais le téléphone seul : il permettrait de lire
 * la conversation d'un autre.
 * - L'invité qui se connecte poursuit la même conversation (alias ajouté).
 * - S'il existait déjà une conversation « compte », les messages invités y sont fusionnés
 *   (ordre chronologique), la conversation invitée est marquée mergedInto (rien n'est perdu).
 */
// Ajoute un message client dans SA conversation (créée si besoin) et la remonte en tête de la messagerie admin.
function appendClientChatMessage(db, { clientId, guestId, name, phone, email, text, source }) {
  db.chats = db.chats || [];
  const now = new Date().toISOString();
  const rawId = String(clientId || guestId || normalizeChatId(email || phone || `CLIENT-${Date.now()}`)).trim();
  const msg = {
    id: `msg-${Date.now()}-${Math.floor(Math.random() * 1000)}`,
    sender: "client",
    senderName: name,
    source,
    text,
    timestamp: now
  };
  const idx = findChatIndex(db, rawId, { guestId }).index;
  let thread;
  if (idx === -1) {
    thread = {
      id: normalizeChatId(rawId),
      clientId: rawId,
      clientName: name,
      clientPhone: phone || "",
      clientEmail: email || "",
      unreadAdmin: 0,
      unreadClient: 0,
      createdAt: now,
      messages: []
    };
  } else {
    thread = db.chats.splice(idx, 1)[0];
  }
  thread.messages = thread.messages || [];
  thread.messages.push(msg);
  if (name) thread.clientName = name;
  if (phone) thread.clientPhone = phone;
  if (email) thread.clientEmail = email;
  thread.lastMessage = text;
  thread.lastMessageAt = now;
  thread.unreadAdmin = (thread.unreadAdmin || 0) + 1;
  db.chats.unshift(thread);
  return thread;
}

function findChatIndex(db, rawId, hints = {}) {
  db.chats = db.chats || [];
  const chats = db.chats;
  const ids = [rawId, normalizeChatId(rawId), hints.guestId, normalizeChatId(hints.guestId || ""), hints.visitorId]
    .filter((x) => x && x !== "guest")
    .map(String);

  const normDigits = (p) => String(p || "").replace(/[^0-9]/g, "");
  const matchEmails = new Set();
  const matchPhones = new Set();
  if (hints.email && String(hints.email).includes("@")) {
    matchEmails.add(String(hints.email).trim().toLowerCase());
  }
  const hPhone = normDigits(hints.phone);
  if (hPhone.length >= 8) matchPhones.add(hPhone.slice(-8));

  // Also enrich email/phone from db.customers & already-matching threads so login/guest threads always unify
  for (const cust of db.customers || []) {
    if (!cust) continue;
    const cIds = [cust.id, cust.accountNumber, cust.visitorId].filter(Boolean).map(String);
    const cEm = String(cust.email || "").trim().toLowerCase();
    const cGEm = String(cust.googleEmail || "").trim().toLowerCase();
    const cPh = normDigits(cust.phone);
    const hit =
      cIds.some((x) => ids.includes(x) || ids.includes(normalizeChatId(x))) ||
      (cEm && matchEmails.has(cEm)) ||
      (cGEm && matchEmails.has(cGEm)) ||
      (cPh.length >= 8 && matchPhones.has(cPh.slice(-8)));
    if (hit) {
      cIds.forEach((x) => {
        if (!ids.includes(x)) ids.push(x);
        const nx = normalizeChatId(x);
        if (nx && nx !== "guest" && !ids.includes(nx)) ids.push(nx);
      });
      if (cEm) matchEmails.add(cEm);
      if (cGEm) matchEmails.add(cGEm);
      if (cPh.length >= 8) matchPhones.add(cPh.slice(-8));
    }
  }

  // Follow mergedInto chains if caller still references an old merged guest ID
  for (const c of chats) {
    if (c.mergedInto && (ids.includes(c.id) || ids.includes(c.clientId))) {
      if (!ids.includes(c.mergedInto)) ids.push(c.mergedInto);
    }
  }

  const owns = (c) => {
    if (c.mergedInto) return false;
    if (
      ids.includes(c.id) ||
      ids.includes(c.clientId) ||
      (c.visitorId && ids.includes(String(c.visitorId))) ||
      (c.aliases || []).some((a) => ids.includes(String(a)))
    ) {
      return true;
    }
    const ce = String(c.clientEmail || "").trim().toLowerCase();
    if (ce && matchEmails.has(ce)) return true;
    const cp = normDigits(c.clientPhone);
    if (cp.length >= 8 && matchPhones.has(cp.slice(-8))) return true;
    return false;
  };

  const matches = chats.map((c, i) => (owns(c) ? i : -1)).filter((i) => i !== -1);
  if (!matches.length) return { index: -1, changed: false };

  // Prefer authenticated non-guest thread as canonical primary thread
  const isGuestLike = (c) => /^(guest-|vis-)/i.test(String(c.clientId || c.id || ""));
  const primaryId = normalizeChatId(rawId);
  let primary = matches.find((i) => !isGuestLike(chats[i]) && (chats[i].id === primaryId || chats[i].clientId === rawId));
  if (primary === undefined) primary = matches.find((i) => !isGuestLike(chats[i]));
  if (primary === undefined) primary = matches.find((i) => chats[i].id === primaryId || chats[i].clientId === rawId);
  if (primary === undefined) primary = matches[0];
  const target = chats[primary];
  let changed = false;

  for (const i of matches) {
    if (i === primary) continue;
    const other = chats[i];
    const seenMsgIds = new Set((target.messages || []).map((m) => m.id).filter(Boolean));
    const mergedMsgs = [...(target.messages || [])];
    for (const m of other.messages || []) {
      if (!m || m.id === "msg-welcome") continue;
      if (m.id && seenMsgIds.has(m.id)) continue;
      if (m.id) seenMsgIds.add(m.id);
      mergedMsgs.push(m);
    }
    target.messages = mergedMsgs.sort((x, y) => String(x.timestamp || "").localeCompare(String(y.timestamp || "")));
    target.unreadAdmin = (target.unreadAdmin || 0) + (other.unreadAdmin || 0);
    target.unreadClient = (target.unreadClient || 0) + (other.unreadClient || 0);
    if (!target.clientAvatar && other.clientAvatar) target.clientAvatar = other.clientAvatar;
    if (!target.clientPhone && other.clientPhone) target.clientPhone = other.clientPhone;
    if (!target.clientEmail && other.clientEmail) target.clientEmail = other.clientEmail;
    if (!target.clientCity && other.clientCity) target.clientCity = other.clientCity;
    if (!target.clientAddress && other.clientAddress) target.clientAddress = other.clientAddress;
    if (!target.visitorId && other.visitorId) target.visitorId = other.visitorId;
    if ((!target.clientName || /invit|vip 3m/i.test(target.clientName)) && other.clientName) {
      target.clientName = other.clientName;
    }
    target.aliases = [...(target.aliases || []), other.id, other.clientId, ...(other.aliases || [])];
    other.unreadAdmin = 0;
    other.unreadClient = 0;
    other.mergedInto = target.id;
    other.mergedAt = new Date().toISOString();
    other.messages = [];
    changed = true;
  }
  const knownIds = new Set([target.id, target.clientId, ...(target.aliases || [])]);
  const newAliases = ids.filter((x) => !knownIds.has(x));
  if (newAliases.length) changed = true;
  target.aliases = Array.from(new Set([...(target.aliases || []), ...newAliases].filter((x) => x && x !== target.id && x !== target.clientId))).slice(-30);
  const last = (target.messages || [])[target.messages.length - 1];
  if (last && changed) { target.lastMessage = last.text; target.lastMessageAt = last.timestamp; }
  return { index: primary, changed };
}

function hasRealClientMessage(chat) {
  return Array.isArray(chat?.messages) && chat.messages.some((m) => m && m.sender === "client");
}

function stripWelcomeMessages(messages) {
  return (Array.isArray(messages) ? messages : []).filter((m) => !String(m?.id || "").startsWith("msg-welcome"));
}

// 1. Get all chat threads (for Admin overview)
// Liste de toutes les conversations : données personnelles, réservée à un administrateur authentifié
app.get("/api/chats", authenticateToken, (req, res) => {
  const db = readDb();
  const chats = (db.chats || []).filter((c) => !c.mergedInto && hasRealClientMessage(c));
  const summaries = chats.map((c) => {
    const cleanMsgs = stripWelcomeMessages(c.messages);
    return {
      id: c.id,
      clientId: c.clientId,
      clientName: c.clientName || "Client 3M",
      clientPhone: c.clientPhone || "",
      clientEmail: c.clientEmail || "",
      unreadAdmin: c.unreadAdmin || 0,
      unreadClient: c.unreadClient || 0,
      lastMessage: c.lastMessage || "",
      lastMessageAt: c.lastMessageAt || c.createdAt,
      messagesCount: cleanMsgs.length
    };
  });
  summaries.sort((a, b) => new Date(b.lastMessageAt || 0) - new Date(a.lastMessageAt || 0));
  res.json(summaries);
});

// 2. Active unread count badge
app.get("/api/chats/active-count", (req, res) => {
  const db = readDb();
  const chats = (db.chats || []).filter((c) => !c.mergedInto && hasRealClientMessage(c));
  const totalUnreadAdmin = chats.reduce((sum, c) => sum + (c.unreadAdmin || 0), 0);
  res.json({ unreadAdmin: totalUnreadAdmin, activeThreads: chats.length });
});

function getEffectiveClientPromo(db, { clientId = "", accountNumber = "", email = "", phone = "" } = {}) {
  const customers = Array.isArray(db.customers) ? db.customers : [];
  const normKeys = new Set(
    [clientId, accountNumber].map((v) => String(v || "").trim().toLowerCase()).filter(Boolean)
  );
  const emailLower = String(email || "").trim().toLowerCase();
  const phoneDigits = String(phone || "").replace(/\D/g, "");
  const phoneTail = phoneDigits.length >= 8 ? phoneDigits.slice(-8) : "";

  const matched = customers.find((c) => {
    if (!c) return false;
    const cId = String(c.id || "").trim().toLowerCase();
    const cAcct = String(c.accountNumber || "").trim().toLowerCase();
    const cUser = String(c.username || "").trim().toLowerCase();
    const cEmail = String(c.email || "").trim().toLowerCase();
    const cDigits = String(c.phone || "").replace(/\D/g, "");
    const cTail = cDigits.length >= 8 ? cDigits.slice(-8) : "";
    return (
      (cId && normKeys.has(cId)) ||
      (cAcct && normKeys.has(cAcct)) ||
      (cUser && normKeys.has(cUser)) ||
      (emailLower && cEmail && cEmail === emailLower) ||
      (phoneTail && cTail && cTail === phoneTail)
    );
  });

  if (!matched || !matched.isPromoActive || !(Number(matched.promoDiscount) > 0)) {
    return { isPromoActive: false, promoDiscount: 0, promoLabel: "", promoExpiresAt: null };
  }
  if (matched.promoExpiresAt && Date.parse(matched.promoExpiresAt) < Date.now()) {
    return { isPromoActive: false, promoDiscount: 0, promoLabel: "", promoExpiresAt: null };
  }
  return {
    isPromoActive: true,
    promoDiscount: Math.min(90, Math.max(1, Number(matched.promoDiscount) || 0)),
    promoLabel: String(matched.promoLabel || `Promo VIP -${matched.promoDiscount}%`),
    promoExpiresAt: matched.promoExpiresAt || null
  };
}

app.get("/api/clients/promo-status", (req, res) => {
  const db = readDb();
  const promo = getEffectiveClientPromo(db, {
    clientId: req.query.clientId || "",
    accountNumber: req.query.accountNumber || "",
    email: req.query.email || "",
    phone: req.query.phone || ""
  });
  res.json({ success: true, ...promo });
});

// Client rental extension request (pending admin availability check & approval)
app.post("/api/bookings/:id/request-extension", (req, res) => {
  const bookingId = String(req.params.id || "").trim();
  const body = req.body || {};
  const requestedReturnDate = String(body.requestedReturnDate || body.newReturnDate || "").trim();
  const extraDays = Number(body.extraDays || 0);
  const reason = String(body.reason || "").trim().slice(0, 400);
  if (!requestedReturnDate && !(extraDays > 0)) {
    return res.status(400).json({ error: "Indiquez la nouvelle date de retour souhaitée ou le nombre de jours supplémentaires." });
  }
  const db = readDb();
  const booking = (db.bookings || []).find((b) => String(b.id) === bookingId || String(b.bookingCode || "") === bookingId);
  if (!booking) {
    return res.status(404).json({ error: "Réservation introuvable." });
  }
  if (String(booking.status || "").toLowerCase().includes("annul")) {
    return res.status(400).json({ error: "Impossible de prolonger une réservation annulée." });
  }
  const now = new Date().toISOString();
  const extReq = {
    id: `EXT-${Date.now()}`,
    bookingId: booking.id,
    customerName: booking.customerName || body.name || "Client",
    customerPhone: booking.customerPhone || body.phone || "",
    customerEmail: booking.customerEmail || body.email || "",
    itemName: booking.carName || booking.itemName || "Véhicule",
    currentReturnDate: booking.dropTime || booking.endDate || "",
    requestedReturnDate,
    extraDays: extraDays > 0 ? extraDays : null,
    reason,
    status: "pending",
    createdAt: now
  };
  db.extensionRequests = db.extensionRequests || [];
  db.extensionRequests.unshift(extReq);
  booking.pendingExtension = extReq;
  writeDb(db);
  notifyAdminOfClientMessage({
    kind: "extension",
    name: extReq.customerName,
    phone: extReq.customerPhone,
    email: extReq.customerEmail,
    text: `⏱️ Demande de prolongation (${extReq.itemName}) — Nouvelle date souhaitée : ${requestedReturnDate || `+${extraDays} jour(s)`}${reason ? ` · Motif : ${reason}` : ""}`,
    ref: extReq.id,
    threadId: booking.accountNumber || booking.customerPhone || extReq.id,
    accountNumber: booking.accountNumber || ""
  });
  res.status(201).json({ success: true, extensionRequest: extReq });
});

function sanitizeMessageForClient(msg) {
  if (!msg || typeof msg !== "object") return msg;
  const { originalText, originalAttachment, deletedBy, deletedByName, ...safeMsg } = msg;
  return safeMsg;
}

// 3. Get thread and messages for a specific client
app.get("/api/chats/:clientId", (req, res) => {
  const db = readDb();
  db.chats = db.chats || [];
  const rawId = req.params.clientId;
  const cleanId = normalizeChatId(rawId);

  const found = findChatIndex(db, rawId, {
    guestId: req.query.guestId,
    email: req.query.email,
    phone: req.query.phone,
  });
  let chat = found.index !== -1 ? db.chats[found.index] : undefined;
  if (found.changed) writeDb(db);

  if (!chat) {
    const customer = (db.customers || []).find(
      (cust) =>
        cust.id === rawId ||
        cust.accountNumber === rawId ||
        (cust.phone && rawId.includes(cust.phone)) ||
        (cust.email && cust.email.toLowerCase() === rawId.toLowerCase())
    );

    const clientName = customer ? customer.name : (req.query.name || "Client VIP 3M");
    const clientPhone = customer ? customer.phone : (req.query.phone || "");
    const clientEmail = customer ? customer.email : (req.query.email || "");

    const typingState = chatTypingState[cleanId] || { clientTypingUntil: 0, adminTypingUntil: 0 };
    const now = Date.now();
    return res.json({
      id: cleanId,
      clientId: rawId,
      clientName,
      clientPhone,
      clientEmail,
      unreadAdmin: 0,
      unreadClient: 0,
      messages: [],
      clientNotifications: [],
      unreadNotifications: 0,
      clientTyping: typingState.clientTypingUntil > now,
      adminTyping: typingState.adminTypingUntil > now
    });
  }

  const typingState = chatTypingState[cleanId] || { clientTypingUntil: 0, adminTypingUntil: 0 };
  const now = Date.now();
  const nowIso = new Date(now).toISOString();
  // Track live client presence (throttled write to db.json every 20s)
  const prevSeenMs = chat.clientLastSeenAt ? Date.parse(chat.clientLastSeenAt) : 0;
  if (!prevSeenMs || now - prevSeenMs >= 20000) {
    chat.clientLastSeenAt = nowIso;
    writeDb(db);
  }
  const clientNotifications = Array.isArray(chat.clientNotifications) ? chat.clientNotifications : [];
  const promo = getEffectiveClientPromo(db, {
    clientId: rawId,
    accountNumber: chat.clientId || chat.id || rawId,
    email: chat.clientEmail || req.query.email || "",
    phone: chat.clientPhone || req.query.phone || ""
  });
  const chatResponse = {
    ...chat,
    promo,
    liveLocation: publicLiveState(liveLocationState(chat)),
    messages: stripWelcomeMessages(chat.messages).map(sanitizeMessageForClient),
    clientNotifications,
    unreadNotifications: clientNotifications.filter((n) => !n.read).length,
    clientTyping: typingState.clientTypingUntil > now,
    adminTyping: typingState.adminTypingUntil > now
  };

  res.json(chatResponse);
});

function sanitizeAvatar(raw) {
  if (raw === undefined) return undefined;
  const s = String(raw || "").trim();
  if (!s) return "";
  if (s.length > 500000) return undefined;
  if (/^https?:\/\/\S+$/i.test(s) || /^data:image\/(jpeg|jpg|png|webp|gif);base64,[A-Za-z0-9+/=]+$/i.test(s)) {
    return s;
  }
  return undefined;
}

/* ═══════════════════════════════════════════════════════════════════════════
   CLIENT PORTAL AUTHENTICATION (Isolated from Admin — scrypt + persistent sessions)
   ═══════════════════════════════════════════════════════════════════════════ */
function hashClientPassword(password) {
  const salt = crypto.randomBytes(16).toString("hex");
  const derived = crypto.scryptSync(String(password), salt, 64).toString("hex");
  return `scrypt$${salt}$${derived}`;
}

function verifyClientPassword(password, storedHash) {
  if (!password || !storedHash) return false;
  const parts = String(storedHash).split("$");
  if (parts.length === 3 && parts[0] === "scrypt") {
    const [, salt, hex] = parts;
    const derived = crypto.scryptSync(String(password), salt, 64);
    const expected = Buffer.from(hex, "hex");
    return derived.length === expected.length && crypto.timingSafeEqual(derived, expected);
  }
  return false;
}

function sha256Hex(val) {
  return crypto.createHash("sha256").update(String(val || "")).digest("hex");
}

function sanitizeClientPublic(c) {
  if (!c) return null;
  const {
    password,
    passwordHash,
    verificationCodeHash,
    verificationCodeExpiresAt,
    verificationAttempts,
    verificationSendHistory,
    resetCodeHash,
    resetCodeExpiresAt,
    resetAttempts,
    resetSendHistory,
    ...safe
  } = c;
  return {
    ...safe,
    role: "client",
    emailVerified: Boolean(c.emailVerified),
    notifications: {
      bookingUpdates: c.notifications?.bookingUpdates !== false,
      promoOffers: c.notifications?.promoOffers !== false,
      chatMessages: c.notifications?.chatMessages !== false,
      soundEnabled: c.notifications?.soundEnabled !== false,
      smsWhatsapp: c.notifications?.smsWhatsapp !== false
    }
  };
}

const CLIENT_OTP_COOLDOWN_MS = 60 * 1000;
const CLIENT_OTP_WINDOW_MS = 60 * 60 * 1000;
const CLIENT_OTP_MAX_PER_HOUR = 5;
const CLIENT_OTP_MAX_ATTEMPTS = 5;

function generateSecure6DigitOtp() {
  return String(crypto.randomInt(100000, 1000000));
}

function checkClientOtpRateLimit(history = []) {
  const now = Date.now();
  const recent = (Array.isArray(history) ? history : []).filter((ts) => Number.isFinite(ts) && now - ts < CLIENT_OTP_WINDOW_MS);
  if (recent.length > 0) {
    const lastTs = Math.max(...recent);
    const elapsed = now - lastTs;
    if (elapsed < CLIENT_OTP_COOLDOWN_MS) {
      return {
        allowed: false,
        retryAfterSeconds: Math.max(1, Math.ceil((CLIENT_OTP_COOLDOWN_MS - elapsed) / 1000)),
        reason: "cooldown",
        recent,
      };
    }
  }
  if (recent.length >= CLIENT_OTP_MAX_PER_HOUR) {
    const oldest = Math.min(...recent);
    return {
      allowed: false,
      retryAfterSeconds: Math.max(60, Math.ceil((CLIENT_OTP_WINDOW_MS - (now - oldest)) / 1000)),
      reason: "hourly_limit",
      recent,
    };
  }
  return { allowed: true, retryAfterSeconds: 0, reason: null, recent };
}

function generateUniqueClientUsername(db, fullName, email) {
  const baseRaw = (fullName || (email ? email.split("@")[0] : "client"))
    .toLowerCase()
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .replace(/[^a-z0-9]+/g, ".")
    .replace(/^\.+|\.+$/g, "")
    .slice(0, 24) || "client";
  const taken = new Set(
    (db.customers || []).map((c) => String(c.username || "").trim().toLowerCase()).filter(Boolean)
  );
  if (!taken.has(baseRaw)) return baseRaw;
  let n = 1;
  while (taken.has(`${baseRaw}${n}`)) n += 1;
  return `${baseRaw}${n}`;
}

function generateUniqueAccountNumber(db) {
  const existing = new Set((db.customers || []).map((c) => String(c.accountNumber || "").toUpperCase()));
  for (let i = 0; i < 40; i += 1) {
    const candidate = `3M-CLI-${Math.floor(1000 + Math.random() * 9000)}`;
    if (!existing.has(candidate)) return candidate;
  }
  return `3M-CLI-${Date.now().toString().slice(-6)}`;
}

function createClientSession(db, customer, rememberMe = false) {
  db.clientSessions = Array.isArray(db.clientSessions) ? db.clientSessions : [];
  const nowMs = Date.now();
  // Prune expired sessions
  db.clientSessions = db.clientSessions.filter((s) => s && s.expiresAtMs > nowMs).slice(-500);
  const rawToken = crypto.randomBytes(32).toString("hex");
  const ttlMs = rememberMe ? 30 * 24 * 3600 * 1000 : 12 * 3600 * 1000;
  db.clientSessions.push({
    tokenHash: sha256Hex(rawToken),
    accountNumber: customer.accountNumber,
    customerId: customer.id,
    rememberMe: Boolean(rememberMe),
    createdAt: new Date(nowMs).toISOString(),
    expiresAtMs: nowMs + ttlMs
  });
  return { token: rawToken, expiresAt: new Date(nowMs + ttlMs).toISOString(), rememberMe: Boolean(rememberMe) };
}

function getBearerToken(req) {
  const h = String(req.headers.authorization || "");
  return h.startsWith("Bearer ") ? h.slice(7).trim() : "";
}

app.post("/api/client/auth/register", async (req, res) => {
  const body = req.body || {};
  const fullName = String(body.name || body.fullName || "").trim().slice(0, 120);
  const email = String(body.email || "").trim().toLowerCase().slice(0, 160);
  const phone = String(body.phone || "").trim().slice(0, 40);
  const password = String(body.password || "");
  const confirmPassword = String(body.confirmPassword || body.confirm_password || "");
  const termsAccepted = Boolean(body.termsAccepted);
  const rememberMe = Boolean(body.rememberMe);
  const city = String(body.city || "Yaoundé").trim().slice(0, 80);

  if (fullName.length < 2) {
    return res.status(400).json({ error: "Veuillez indiquer votre nom complet (au moins 2 caractères)." });
  }
  if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) {
    return res.status(400).json({ error: "Veuillez saisir une adresse e-mail valide." });
  }
  if (phone.replace(/\D/g, "").length < 8) {
    return res.status(400).json({ error: "Veuillez saisir un numéro de téléphone valide." });
  }
  if (password.length < 8 || !/[A-Za-z]/.test(password) || !/\d/.test(password)) {
    return res.status(400).json({ error: "Le mot de passe doit contenir au moins 8 caractères avec des lettres et des chiffres." });
  }
  if (confirmPassword && password !== confirmPassword) {
    return res.status(400).json({ error: "Les deux mots de passe ne correspondent pas." });
  }
  if (!termsAccepted) {
    return res.status(400).json({ error: "Veuillez accepter les conditions générales d'utilisation." });
  }

  const db = readDb();
  db.customers = db.customers || [];
  const phoneDigits = phone.replace(/\D/g, "");
  const phoneTail = phoneDigits.slice(-8);

  const duplicateEmail = db.customers.find((c) => String(c.email || "").trim().toLowerCase() === email);
  if (duplicateEmail) {
    return res.status(409).json({ error: "Un compte client existe déjà avec cette adresse e-mail." });
  }
  const duplicatePhone = db.customers.find((c) => {
    const d = String(c.phone || "").replace(/\D/g, "");
    return d.length >= 8 && d.slice(-8) === phoneTail;
  });
  if (duplicatePhone) {
    return res.status(409).json({ error: "Un compte client existe déjà avec ce numéro de téléphone." });
  }

  const now = new Date().toISOString();
  const nowMs = Date.now();
  const verificationCode = generateSecure6DigitOtp();
  const lang = String(body.language || "fr").slice(0, 12);
  const customer = {
    id: `CUST-${Date.now().toString().slice(-6)}`,
    accountNumber: generateUniqueAccountNumber(db),
    name: fullName,
    username: generateUniqueClientUsername(db, fullName, email),
    email,
    phone,
    city,
    address: "",
    avatar: "",
    language: lang,
    hourFormat: "24-hour",
    role: "client",
    status: "Actif VIP",
    tier: "Bronze VIP",
    termsAcceptedAt: now,
    emailVerified: false,
    verificationCodeHash: sha256Hex(verificationCode),
    verificationCodeExpiresAt: nowMs + 15 * 60 * 1000,
    verificationAttempts: 0,
    verificationSendHistory: [nowMs],
    passwordHash: hashClientPassword(password),
    notifications: {
      bookingUpdates: true,
      promoOffers: true,
      chatMessages: true,
      soundEnabled: true,
      smsWhatsapp: true
    },
    totalBookings: 0,
    totalSpent: 0,
    createdAt: now,
    updatedAt: now
  };

  db.customers.unshift(customer);
  const sess = createClientSession(db, customer, rememberMe);
  writeDb(db);

  const emailResult = await sendVerificationOtpEmail({
    to: email,
    name: fullName,
    code: verificationCode,
    lang,
    expiresMinutes: 15,
  });

  res.status(201).json({
    success: true,
    token: sess.token,
    expiresAt: sess.expiresAt,
    rememberMe: sess.rememberMe,
    emailVerificationRequired: true,
    emailSent: Boolean(emailResult && emailResult.ok),
    client: sanitizeClientPublic(customer)
  });
});

app.post("/api/client/auth/login", (req, res) => {
  const body = req.body || {};
  const identifier = String(body.identifier || body.email || body.username || "").trim();
  const password = String(body.password || "");
  const rememberMe = Boolean(body.rememberMe);

  if (!identifier || !password) {
    return res.status(400).json({ error: "Veuillez saisir votre identifiant et votre mot de passe." });
  }

  const db = readDb();
  db.customers = db.customers || [];
  const lower = identifier.toLowerCase();
  const digits = identifier.replace(/\D/g, "");
  const tail = digits.length >= 8 ? digits.slice(-8) : "";

  const idx = db.customers.findIndex((c) => {
    const cEmail = String(c.email || "").trim().toLowerCase();
    const cUser = String(c.username || "").trim().toLowerCase();
    const cAcct = String(c.accountNumber || "").trim().toLowerCase();
    const cDigits = String(c.phone || "").replace(/\D/g, "");
    return (
      (cEmail && cEmail === lower) ||
      (cUser && cUser === lower) ||
      (cAcct && cAcct === lower) ||
      (tail && cDigits.length >= 8 && cDigits.slice(-8) === tail)
    );
  });

  if (idx === -1) {
    return res.status(401).json({ error: "Identifiant ou mot de passe incorrect." });
  }

  const customer = db.customers[idx];
  if (customer.status === "Suspendu" || customer.status === "Désactivé") {
    return res.status(403).json({ error: "Ce compte client est suspendu. Contactez notre support." });
  }

  let valid = false;
  if (customer.passwordHash) {
    valid = verifyClientPassword(password, customer.passwordHash);
  } else if (customer.password && String(customer.password) === password) {
    // Seamless upgrade of legacy plaintext password to scrypt hash
    valid = true;
    customer.passwordHash = hashClientPassword(password);
    delete customer.password;
  }

  if (!valid) {
    return res.status(401).json({ error: "Identifiant ou mot de passe incorrect." });
  }

  customer.lastLoginAt = new Date().toISOString();
  const sess = createClientSession(db, customer, rememberMe);
  writeDb(db);

  res.json({
    success: true,
    token: sess.token,
    expiresAt: sess.expiresAt,
    rememberMe: sess.rememberMe,
    client: sanitizeClientPublic(customer)
  });
});

app.post("/api/client/auth/google", (req, res) => {
  const body = req.body || {};
  const email = String(body.email || "").trim().toLowerCase().slice(0, 160);
  const name = String(body.name || "").trim().slice(0, 120);
  const uid = String(body.uid || "").trim().slice(0, 128);
  const avatar = sanitizeAvatar(body.avatar || body.photoURL || "");
  const rememberMe = body.rememberMe !== false;

  if (!email || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) {
    return res.status(400).json({ error: "Adresse e-mail Google invalide." });
  }

  const db = readDb();
  db.customers = db.customers || [];
  const now = new Date().toISOString();
  let idx = db.customers.findIndex((c) => String(c.email || "").trim().toLowerCase() === email);
  let customer;

  if (idx >= 0) {
    customer = {
      ...db.customers[idx],
      name: db.customers[idx].name || name || email.split("@")[0],
      email: db.customers[idx].email || email,
      googleEmail: email,
      provider: "google",
      googleUid: uid || db.customers[idx].googleUid || "",
      avatar: db.customers[idx].avatar || avatar || "",
      emailVerified: true,
      lastLoginAt: now,
      updatedAt: now
    };
    db.customers[idx] = customer;
  } else {
    customer = {
      id: `CUST-${Date.now().toString().slice(-6)}`,
      accountNumber: generateUniqueAccountNumber(db),
      name: name || email.split("@")[0],
      username: generateUniqueClientUsername(db, name, email),
      email,
      googleEmail: email,
      provider: "google",
      phone: String(body.phone || "").trim().slice(0, 40),
      city: "Yaoundé",
      address: "",
      avatar: avatar || "",
      language: String(body.language || "fr").slice(0, 12),
      hourFormat: "24-hour",
      role: "client",
      googleUid: uid,
      emailVerified: true,
      status: "Actif VIP",
      tier: "Bronze VIP",
      notifications: {
        bookingUpdates: true,
        promoOffers: true,
        chatMessages: true,
        soundEnabled: true,
        smsWhatsapp: true
      },
      totalBookings: 0,
      totalSpent: 0,
      createdAt: now,
      lastLoginAt: now,
      updatedAt: now
    };
    db.customers.unshift(customer);
  }

  const sess = createClientSession(db, customer, rememberMe);
  writeDb(db);

  res.json({
    success: true,
    token: sess.token,
    expiresAt: sess.expiresAt,
    rememberMe: sess.rememberMe,
    client: sanitizeClientPublic(customer)
  });
});

app.get("/api/client/auth/me", (req, res) => {
  const token = getBearerToken(req);
  if (!token) return res.status(401).json({ error: "Session absente." });
  const db = readDb();
  const h = sha256Hex(token);
  const sess = (db.clientSessions || []).find((s) => s.tokenHash === h && s.expiresAtMs > Date.now());
  if (!sess) return res.status(401).json({ error: "Session expirée ou invalide." });
  const customer = (db.customers || []).find(
    (c) => c.accountNumber === sess.accountNumber || c.id === sess.customerId
  );
  if (!customer) return res.status(401).json({ error: "Compte introuvable." });
  res.json({ success: true, client: sanitizeClientPublic(customer) });
});

app.post("/api/client/auth/logout", (req, res) => {
  const token = getBearerToken(req);
  if (token) {
    const db = readDb();
    const h = sha256Hex(token);
    db.clientSessions = (db.clientSessions || []).filter((s) => s.tokenHash !== h);
    writeDb(db);
  }
  res.json({ success: true });
});

app.post("/api/client/auth/verify-email", (req, res) => {
  const body = req.body || {};
  const email = String(body.email || "").trim().toLowerCase();
  const code = String(body.code || "").trim();
  if (!email || !code) return res.status(400).json({ error: "E-mail et code requis." });

  const db = readDb();
  const customer = (db.customers || []).find((c) => String(c.email || "").trim().toLowerCase() === email);
  if (!customer || !customer.verificationCodeHash) {
    return res.status(400).json({ error: "Code de vérification invalide ou expiré." });
  }
  if (customer.verificationCodeExpiresAt && customer.verificationCodeExpiresAt < Date.now()) {
    delete customer.verificationCodeHash;
    delete customer.verificationCodeExpiresAt;
    writeDb(db);
    return res.status(400).json({ error: "Ce code a expiré. Demandez un nouveau code." });
  }
  const attempts = Number(customer.verificationAttempts || 0) + 1;
  if (attempts > CLIENT_OTP_MAX_ATTEMPTS) {
    delete customer.verificationCodeHash;
    delete customer.verificationCodeExpiresAt;
    writeDb(db);
    return res.status(429).json({ error: "Nombre maximal de tentatives dépassé. Demandez un nouveau code." });
  }
  if (sha256Hex(code) !== customer.verificationCodeHash) {
    customer.verificationAttempts = attempts;
    if (attempts >= CLIENT_OTP_MAX_ATTEMPTS) {
      delete customer.verificationCodeHash;
      delete customer.verificationCodeExpiresAt;
    }
    writeDb(db);
    return res.status(400).json({ error: "Code de vérification incorrect." });
  }
  customer.emailVerified = true;
  delete customer.verificationCodeHash;
  delete customer.verificationCodeExpiresAt;
  delete customer.verificationAttempts;
  writeDb(db);
  res.json({ success: true, client: sanitizeClientPublic(customer) });
});

app.post("/api/client/auth/resend-verification", async (req, res) => {
  const email = String((req.body || {}).email || "").trim().toLowerCase();
  const reqLang = String((req.body || {}).language || "").trim();
  if (!email) return res.status(400).json({ error: "Adresse e-mail requise." });
  const db = readDb();
  const customer = (db.customers || []).find((c) => String(c.email || "").trim().toLowerCase() === email);
  if (customer && !customer.emailVerified) {
    const rate = checkClientOtpRateLimit(customer.verificationSendHistory);
    if (!rate.allowed) {
      return res.status(429).json({
        error: rate.reason === "cooldown"
          ? `Veuillez patienter ${rate.retryAfterSeconds} secondes avant de demander un nouveau code.`
          : "Limite horaire de renvoi atteinte. Réessayez plus tard.",
        retryAfterSeconds: rate.retryAfterSeconds,
      });
    }
    const nowMs = Date.now();
    const code = generateSecure6DigitOtp();
    customer.verificationCodeHash = sha256Hex(code);
    customer.verificationCodeExpiresAt = nowMs + 15 * 60 * 1000;
    customer.verificationAttempts = 0;
    customer.verificationSendHistory = [...rate.recent, nowMs];
    writeDb(db);

    const emailResult = await sendVerificationOtpEmail({
      to: customer.email,
      name: customer.name || customer.username,
      code,
      lang: reqLang || customer.language || "fr",
      expiresMinutes: 15,
    });
    if (!emailResult.ok) {
      return res.status(502).json({
        error: "Impossible d'envoyer l'e-mail de vérification pour le moment. Réessayez dans quelques instants.",
      });
    }
  }
  res.json({ success: true, message: "Si un compte non vérifié correspond, un nouveau code de vérification a été envoyé." });
});

app.post("/api/client/auth/forgot-password", async (req, res) => {
  const email = String((req.body || {}).email || "").trim().toLowerCase();
  const reqLang = String((req.body || {}).language || "").trim();
  if (!email || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) {
    return res.status(400).json({ error: "Veuillez saisir une adresse e-mail valide." });
  }
  const db = readDb();
  const customer = (db.customers || []).find((c) => String(c.email || "").trim().toLowerCase() === email);
  if (customer) {
    const rate = checkClientOtpRateLimit(customer.resetSendHistory);
    if (!rate.allowed) {
      return res.status(429).json({
        error: rate.reason === "cooldown"
          ? `Veuillez patienter ${rate.retryAfterSeconds} secondes avant de demander un nouveau code.`
          : "Limite horaire atteinte. Veuillez réessayer plus tard.",
        retryAfterSeconds: rate.retryAfterSeconds,
      });
    }
    const nowMs = Date.now();
    const code = generateSecure6DigitOtp();
    customer.resetCodeHash = sha256Hex(code);
    customer.resetCodeExpiresAt = nowMs + 30 * 60 * 1000; // 30 minutes
    customer.resetAttempts = 0;
    customer.resetSendHistory = [...rate.recent, nowMs];
    writeDb(db);

    await sendPasswordResetOtpEmail({
      to: customer.email,
      name: customer.name || customer.username,
      code,
      lang: reqLang || customer.language || "fr",
      expiresMinutes: 30,
    });
  }
  // Never reveal whether email exists
  res.json({
    success: true,
    message: "Si un compte client correspond à cet e-mail, un code de réinitialisation a été envoyé."
  });
});

app.post("/api/client/auth/reset-password", async (req, res) => {
  const body = req.body || {};
  const email = String(body.email || "").trim().toLowerCase();
  const code = String(body.code || "").trim();
  const password = String(body.password || "");
  if (!email || !code || !password) {
    return res.status(400).json({ error: "Tous les champs sont requis." });
  }
  if (password.length < 8 || !/[A-Za-z]/.test(password) || !/\d/.test(password)) {
    return res.status(400).json({ error: "Le nouveau mot de passe doit contenir au moins 8 caractères avec des lettres et des chiffres." });
  }
  const db = readDb();
  const customer = (db.customers || []).find((c) => String(c.email || "").trim().toLowerCase() === email);
  if (!customer || !customer.resetCodeHash || customer.resetCodeExpiresAt < Date.now()) {
    return res.status(400).json({ error: "Code de réinitialisation invalide ou expiré." });
  }
  const attempts = Number(customer.resetAttempts || 0) + 1;
  if (attempts > CLIENT_OTP_MAX_ATTEMPTS || sha256Hex(code) !== customer.resetCodeHash) {
    customer.resetAttempts = attempts;
    if (attempts >= CLIENT_OTP_MAX_ATTEMPTS) {
      delete customer.resetCodeHash;
      delete customer.resetCodeExpiresAt;
    }
    writeDb(db);
    return res.status(attempts > CLIENT_OTP_MAX_ATTEMPTS ? 429 : 400).json({
      error: attempts >= CLIENT_OTP_MAX_ATTEMPTS
        ? "Nombre maximal de tentatives dépassé. Demandez un nouveau code."
        : "Code de réinitialisation invalide ou expiré."
    });
  }
  customer.passwordHash = hashClientPassword(password);
  delete customer.password;
  delete customer.resetCodeHash;
  delete customer.resetCodeExpiresAt;
  delete customer.resetAttempts;
  // Invalidate existing sessions on password reset
  db.clientSessions = (db.clientSessions || []).filter((s) => s.accountNumber !== customer.accountNumber);
  writeDb(db);
  await sendPasswordChangedEmail({
    to: customer.email,
    name: customer.name || customer.username,
    lang: customer.language || "fr",
  });
  res.json({ success: true, message: "Votre mot de passe a été réinitialisé. Vous pouvez vous connecter." });
});

app.post("/api/client/auth/validate-reset-token", (req, res) => {
  const body = req.body || {};
  const email = String(body.email || "").trim().toLowerCase();
  const code = String(body.code || "").trim();
  if (!email || !code) {
    return res.status(400).json({ valid: false, error: "E-mail et code requis." });
  }
  const db = readDb();
  const customer = (db.customers || []).find((c) => String(c.email || "").trim().toLowerCase() === email);
  if (!customer || !customer.resetCodeHash || customer.resetCodeExpiresAt < Date.now()) {
    return res.status(400).json({ valid: false, error: "Code de réinitialisation invalide ou expiré." });
  }
  if (sha256Hex(code) !== customer.resetCodeHash) {
    return res.status(400).json({ valid: false, error: "Code de réinitialisation incorrect." });
  }
  return res.json({ valid: true });
});

app.post("/api/client/auth/change-email", async (req, res) => {
  const token = getBearerToken(req);
  if (!token) return res.status(401).json({ error: "Authentification requise." });
  const newEmail = String((req.body || {}).newEmail || (req.body || {}).email || "").trim().toLowerCase().slice(0, 160);
  if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(newEmail)) {
    return res.status(400).json({ error: "Veuillez saisir une nouvelle adresse e-mail valide." });
  }
  const db = readDb();
  const h = sha256Hex(token);
  const sess = (db.clientSessions || []).find((s) => s.tokenHash === h && s.expiresAtMs > Date.now());
  if (!sess) return res.status(401).json({ error: "Session expirée ou invalide." });
  const customer = (db.customers || []).find(
    (c) => c.accountNumber === sess.accountNumber || c.id === sess.customerId
  );
  if (!customer) return res.status(404).json({ error: "Compte introuvable." });

  const duplicate = (db.customers || []).find(
    (c) => c.id !== customer.id && String(c.email || "").trim().toLowerCase() === newEmail
  );
  if (duplicate) {
    return res.status(409).json({ error: "Cette adresse e-mail est déjà utilisée par un autre compte." });
  }

  const rate = checkClientOtpRateLimit(customer.verificationSendHistory);
  if (!rate.allowed) {
    return res.status(429).json({
      error: `Veuillez patienter ${rate.retryAfterSeconds} secondes avant de changer d'adresse.`,
      retryAfterSeconds: rate.retryAfterSeconds,
    });
  }

  const nowMs = Date.now();
  const code = generateSecure6DigitOtp();
  customer.email = newEmail;
  customer.emailVerified = false;
  customer.verificationCodeHash = sha256Hex(code);
  customer.verificationCodeExpiresAt = nowMs + 15 * 60 * 1000;
  customer.verificationAttempts = 0;
  customer.verificationSendHistory = [...rate.recent, nowMs];
  customer.updatedAt = new Date(nowMs).toISOString();
  writeDb(db);

  const emailResult = await sendVerificationOtpEmail({
    to: newEmail,
    name: customer.name || customer.username,
    code,
    lang: (req.body || {}).language || customer.language || "fr",
    expiresMinutes: 15,
  });

  res.json({
    success: true,
    emailSent: Boolean(emailResult && emailResult.ok),
    client: sanitizeClientPublic(customer),
    message: "Adresse e-mail mise à jour. Un nouveau code de vérification a été envoyé.",
  });
});

app.post("/api/client/auth/change-password", async (req, res) => {
  const token = getBearerToken(req);
  if (!token) return res.status(401).json({ error: "Authentification requise." });
  const body = req.body || {};
  const currentPassword = String(body.currentPassword || "");
  const newPassword = String(body.newPassword || "");
  const confirmPassword = String(body.confirmPassword || "");

  if (!currentPassword || !newPassword) {
    return res.status(400).json({ error: "Le mot de passe actuel et le nouveau mot de passe sont requis." });
  }
  if (newPassword.length < 8 || !/[A-Za-z]/.test(newPassword) || !/\d/.test(newPassword)) {
    return res.status(400).json({ error: "Le nouveau mot de passe doit contenir au moins 8 caractères avec des lettres et des chiffres." });
  }
  if (confirmPassword && newPassword !== confirmPassword) {
    return res.status(400).json({ error: "Les deux nouveaux mots de passe ne correspondent pas." });
  }

  const db = readDb();
  const h = sha256Hex(token);
  const sess = (db.clientSessions || []).find((s) => s.tokenHash === h && s.expiresAtMs > Date.now());
  if (!sess) return res.status(401).json({ error: "Session expirée ou invalide." });
  const customer = (db.customers || []).find(
    (c) => c.accountNumber === sess.accountNumber || c.id === sess.customerId
  );
  if (!customer) return res.status(404).json({ error: "Compte introuvable." });

  const currentValid = customer.passwordHash
    ? verifyClientPassword(currentPassword, customer.passwordHash)
    : (customer.password && String(customer.password) === currentPassword);

  if (!currentValid) {
    return res.status(400).json({ error: "Le mot de passe actuel est incorrect." });
  }
  if (currentPassword === newPassword) {
    return res.status(400).json({ error: "Le nouveau mot de passe doit être différent de l'actuel." });
  }

  customer.passwordHash = hashClientPassword(newPassword);
  delete customer.password;
  customer.updatedAt = new Date().toISOString();
  // Keep current session active; invalidate all other sessions for this user
  db.clientSessions = (db.clientSessions || []).filter(
    (s) => s.accountNumber !== customer.accountNumber || s.tokenHash === h
  );
  writeDb(db);

  if (customer.email) {
    await sendPasswordChangedEmail({
      to: customer.email,
      name: customer.name || customer.username,
      lang: customer.language || "fr",
    });
  }

  res.json({
    success: true,
    message: "Votre mot de passe a été modifié avec succès.",
  });
});

// Client Notification Preferences (GET & PUT) + Marketing Unsubscribe (GET)
app.get("/api/client/notification-preferences", (req, res) => {
  const token = getBearerToken(req);
  if (!token) return res.status(401).json({ error: "Authentification requise." });
  const db = readDb();
  const h = sha256Hex(token);
  const sess = (db.clientSessions || []).find((s) => s.tokenHash === h && s.expiresAtMs > Date.now());
  if (!sess) return res.status(401).json({ error: "Session expirée ou invalide." });
  const customer = (db.customers || []).find(
    (c) => c.accountNumber === sess.accountNumber || c.id === sess.customerId
  );
  if (!customer) return res.status(404).json({ error: "Compte introuvable." });
  res.json({
    success: true,
    preferences: {
      bookingUpdates: customer.notifications?.bookingUpdates !== false,
      paymentNotifications: customer.notifications?.paymentNotifications !== false,
      serviceReminders: customer.notifications?.serviceReminders !== false,
      promoOffers: customer.notifications?.promoOffers !== false,
      marketingConsent: customer.notifications?.marketingConsent !== false,
      unsubscribedMarketing: Boolean(customer.notifications?.unsubscribedMarketing),
    },
  });
});

app.put("/api/client/notification-preferences", (req, res) => {
  const token = getBearerToken(req);
  if (!token) return res.status(401).json({ error: "Authentification requise." });
  const db = readDb();
  const h = sha256Hex(token);
  const sess = (db.clientSessions || []).find((s) => s.tokenHash === h && s.expiresAtMs > Date.now());
  if (!sess) return res.status(401).json({ error: "Session expirée ou invalide." });
  const customer = (db.customers || []).find(
    (c) => c.accountNumber === sess.accountNumber || c.id === sess.customerId
  );
  if (!customer) return res.status(404).json({ error: "Compte introuvable." });
  const b = req.body || {};
  customer.notifications = {
    ...(customer.notifications || {}),
    bookingUpdates: b.bookingUpdates !== false,
    paymentNotifications: b.paymentNotifications !== false,
    serviceReminders: b.serviceReminders !== false,
    promoOffers: Boolean(b.promoOffers),
    marketingConsent: Boolean(b.marketingConsent),
    unsubscribedMarketing: !Boolean(b.marketingConsent),
  };
  customer.updatedAt = new Date().toISOString();
  writeDb(db);
  res.json({ success: true, preferences: customer.notifications });
});

app.get("/api/client/unsubscribe", (req, res) => {
  const token = String(req.query.token || "").trim();
  if (!token || !token.includes(".")) {
    return res.status(400).send("<h3>Lien de désinscription invalide.</h3>");
  }
  const idx = token.lastIndexOf(".");
  const b64Email = token.slice(0, idx);
  const sig = token.slice(idx + 1);
  let email = "";
  try {
    email = Buffer.from(b64Email.replace(/-/g, "+").replace(/_/g, "/"), "base64").toString("utf8").trim().toLowerCase();
  } catch (_) {
    return res.status(400).send("<h3>Lien de désinscription invalide.</h3>");
  }
  const secret = process.env.SECRET_KEY || "3m-services-unsub-secret";
  const expected = crypto.createHmac("sha256", secret).update(email).digest("hex").slice(0, 32);
  if (sig !== expected) {
    return res.status(403).send("<h3>Signature de désinscription invalide.</h3>");
  }
  const db = readDb();
  (db.customers || []).forEach((c) => {
    if (String(c.email || "").trim().toLowerCase() === email) {
      c.notifications = {
        ...(c.notifications || {}),
        promoOffers: false,
        marketingConsent: false,
        unsubscribedMarketing: true,
      };
    }
  });
  writeDb(db);
  res.send(
    `<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8"><title>Désinscription – 3M SERVICES</title></head><body style="font-family:sans-serif;max-width:520px;margin:60px auto;padding:24px;text-align:center;"><h2>Désinscription confirmée</h2><p>L'adresse <strong>${email}</strong> ne recevra plus d'e-mails promotionnels ou marketing de 3M SERVICES.</p><p style="color:#666;font-size:13px;">Les e-mails de sécurité et de confirmation de réservation/paiement restent actifs.</p><a href="https://3mservice.shop">Retourner sur 3mservice.shop</a></body></html>`
  );
});

// Public client profile sync (create / update personal info + avatar + notification prefs across customers, existing chats & bookings)
app.post("/api/clients/sync-profile", (req, res) => {
  const body = req.body || {};
  const accountNumber = String(body.accountNumber || body.clientId || "").trim();
  const guestId = String(body.guestId || "").trim();
  const name = String(body.name || body.username || "").trim().slice(0, 120);
  const username = String(body.username || name || "").trim().slice(0, 120);
  const phone = String(body.phone || "").trim().slice(0, 40);
  const email = String(body.email || "").trim().slice(0, 160);
  const city = String(body.city || "").trim().slice(0, 80);
  const address = String(body.address || "").trim().slice(0, 200);
  const language = String(body.language || "").trim().slice(0, 16);
  const previousEmail = String(body.previousEmail || "").trim().toLowerCase();
  const previousPhone = String(body.previousPhone || "").replace(/\D/g, "");
  const avatar = sanitizeAvatar(body.avatar);
  const notifications = body.notifications && typeof body.notifications === "object" ? {
    bookingUpdates: body.notifications.bookingUpdates !== false,
    promoOffers: body.notifications.promoOffers !== false,
    chatMessages: body.notifications.chatMessages !== false,
    soundEnabled: body.notifications.soundEnabled !== false,
    smsWhatsapp: body.notifications.smsWhatsapp !== false
  } : undefined;

  if (!accountNumber && !email && !phone && !guestId) {
    return res.status(400).json({ error: "Identifiant client requis." });
  }

  const db = readDb();
  db.customers = db.customers || [];
  db.chats = db.chats || [];
  db.bookings = db.bookings || [];

  const normAcct = accountNumber ? normalizeChatId(accountNumber) : "";
  const normGuest = guestId ? normalizeChatId(guestId) : "";
  const emailLower = email.toLowerCase();
  const phoneDigits = phone.replace(/\D/g, "");
  const phoneTail = phoneDigits.length >= 8 ? phoneDigits.slice(-8) : "";
  const prevPhoneTail = previousPhone.length >= 8 ? previousPhone.slice(-8) : "";
  const now = new Date().toISOString();

  const matchesClient = (rec) => {
    if (!rec) return false;
    const recId = normalizeChatId(rec.id || "");
    const recClientId = normalizeChatId(rec.clientId || "");
    const recAcct = normalizeChatId(rec.accountNumber || "");
    const recEmail = String(rec.email || rec.clientEmail || rec.customerEmail || "").trim().toLowerCase();
    const recPhone = String(rec.phone || rec.clientPhone || rec.customerPhone || "").replace(/\D/g, "");
    const recTail = recPhone.length >= 8 ? recPhone.slice(-8) : "";

    if (normAcct && (recId === normAcct || recClientId === normAcct || recAcct === normAcct)) return true;
    if (normGuest && (recId === normGuest || recClientId === normGuest)) return true;
    if (emailLower && recEmail && recEmail === emailLower) return true;
    if (previousEmail && recEmail && recEmail === previousEmail) return true;
    if (phoneTail && recTail && recTail === phoneTail) return true;
    if (prevPhoneTail && recTail && recTail === prevPhoneTail) return true;
    return false;
  };

  // 1. Upsert in db.customers
  let custIdx = db.customers.findIndex(matchesClient);
  if (custIdx >= 0) {
    const cur = db.customers[custIdx];
    db.customers[custIdx] = {
      ...cur,
      ...(accountNumber ? { accountNumber } : {}),
      ...(name ? { name } : {}),
      ...(username ? { username } : {}),
      ...(phone ? { phone } : {}),
      ...(email ? { email } : {}),
      ...(city ? { city } : {}),
      ...(address ? { address } : {}),
      ...(language ? { language } : {}),
      ...(avatar !== undefined ? { avatar } : {}),
      ...(notifications ? { notifications } : {}),
      updatedAt: now
    };
  } else {
    const newCustomer = {
      id: accountNumber || `CUST-${Date.now().toString().slice(-6)}`,
      accountNumber: accountNumber || `3M-CLI-${Math.floor(1000 + Math.random() * 9000)}`,
      name: name || "Client 3M VIP",
      username: username || name || "Client 3M VIP",
      phone,
      email,
      city: city || "Yaoundé",
      address,
      language: language || "fr",
      avatar: avatar || "",
      ...(notifications ? { notifications } : {}),
      status: "Actif VIP",
      createdAt: now,
      updatedAt: now
    };
    db.customers.unshift(newCustomer);
    custIdx = 0;
  }

  // 2. Propagate to all matching existing chat threads & their client messages
  let updatedChats = 0;
  db.chats.forEach((chat) => {
    if (!matchesClient(chat)) return;
    if (name) chat.clientName = name;
    if (phone) chat.clientPhone = phone;
    if (email) chat.clientEmail = email;
    if (city) chat.clientCity = city;
    if (address) chat.clientAddress = address;
    if (avatar !== undefined) chat.clientAvatar = avatar;
    if (name && Array.isArray(chat.messages)) {
      chat.messages.forEach((m) => {
        if (m && m.sender === "client") {
          m.senderName = name;
        }
      });
    }
    updatedChats += 1;
  });

  // 3. Propagate to matching bookings
  db.bookings.forEach((b) => {
    if (!matchesClient(b)) return;
    if (name) b.customerName = name;
    if (phone) b.customerPhone = phone;
    if (email) b.customerEmail = email;
    if (avatar !== undefined) b.customerAvatar = avatar;
  });

  writeDb(db);
  res.json({ success: true, updatedChats, customer: db.customers[custIdx] });
});

// 4. Send message in a client thread (by client or by admin)
app.post("/api/chats/:clientId/messages", (req, res) => {
  const { text, sender, senderName, carInfo, clientName, clientPhone, clientEmail } = req.body;
  const clientAvatar = sanitizeAvatar(req.body.clientAvatar);
  if (!text || !text.trim()) {
    return res.status(400).json({ error: "Le message ne peut pas être vide." });
  }

  const db = readDb();
  db.chats = db.chats || [];
  const rawId = req.params.clientId;
  const cleanId = normalizeChatId(rawId);

  let chatIndex = findChatIndex(db, rawId, {
    guestId: req.body.guestId,
    email: clientEmail,
    phone: clientPhone,
  }).index;

  const isClient = sender !== "admin";
  const now = new Date().toISOString();

  const newMsg = {
    id: `msg-${Date.now()}-${Math.floor(Math.random() * 1000)}`,
    sender: isClient ? "client" : "admin",
    senderName: senderName || (isClient ? (clientName || "Client") : "Conciergerie VIP 3M"),
    text: text.trim(),
    carInfo: carInfo || null,
    timestamp: now
  };

  if (chatIndex === -1) {
    const newChat = {
      id: cleanId,
      clientId: rawId,
      clientName: clientName || (isClient ? senderName : "Client VIP 3M"),
      clientPhone: clientPhone || "",
      clientEmail: clientEmail || "",
      clientAvatar: clientAvatar || "",
      unreadAdmin: isClient ? 1 : 0,
      unreadClient: isClient ? 0 : 1,
      createdAt: now,
      lastMessageAt: now,
      lastMessage: newMsg.text,
      messages: [newMsg]
    };
    if (!isClient) {
      appendClientNotification(newChat, {
        msgId: newMsg.id,
        title: "Nouveau message — Conciergerie 3M",
        message: newMsg.text,
        senderName: newMsg.senderName,
        type: "chat",
        createdAt: now
      });
    }
    db.chats.unshift(newChat);
  } else {
    const chat = db.chats[chatIndex];
    chat.messages = chat.messages || [];
    chat.messages.push(newMsg);
    chat.lastMessage = newMsg.text;
    chat.lastMessageAt = now;
    if (clientName) chat.clientName = clientName;
    if (clientPhone) chat.clientPhone = clientPhone;
    if (clientEmail) chat.clientEmail = clientEmail;
    if (clientAvatar !== undefined && clientAvatar !== "") chat.clientAvatar = clientAvatar;

    if (isClient) {
      chat.unreadAdmin = (chat.unreadAdmin || 0) + 1;
    } else {
      chat.unreadClient = (chat.unreadClient || 0) + 1;
      appendClientNotification(chat, {
        msgId: newMsg.id,
        title: "Nouveau message — Conciergerie 3M",
        message: newMsg.text,
        senderName: newMsg.senderName,
        type: "chat",
        createdAt: now
      });
    }
    // Always keep the most recently active conversation at the top of db.chats
    if (chatIndex > 0) {
      const moved = db.chats.splice(chatIndex, 1)[0];
      db.chats.unshift(moved);
    }
    db.chats[chatIndex] = chat;
  }

  writeDb(db);
  if (isClient) {
    const thread = db.chats[findChatIndex(db, rawId).index] || {};
    notifyAdminOfClientMessage({
      kind: "chat",
      name: thread.clientName || clientName || senderName || "",
      phone: thread.clientPhone || clientPhone || "",
      email: thread.clientEmail || "",
      text: newMsg.text || (newMsg.attachment ? "[pièce jointe]" : ""),
      ref: thread.id || cleanId,
      threadId: thread.id || cleanId,
      accountNumber: thread.clientId || rawId
    });
  } else {
    // Admin replied to client -> emit automated email notification
    const thread = db.chats[findChatIndex(db, rawId).index] || {};
    if (thread.clientEmail && newMsg.text) {
      emitBusinessNotificationEvent({
        event_type: "support_admin_response",
        email: thread.clientEmail,
        reference: thread.id || cleanId,
        idempotency_key: `chat_admin_reply:${newMsg.id}`,
        preferences: getClientNotificationPrefs(db, thread.clientEmail),
        data: {
          name: thread.clientName || "Client VIP",
          reference: thread.id || cleanId,
          message_excerpt: String(newMsg.text).slice(0, 350),
          action_url: "https://3mservice.shop/chat",
        },
      });
    }
  }
  res.status(201).json({ success: true, message: newMsg });
});

// 5. Mark messages as read
app.post("/api/chats/:clientId/read", (req, res) => {
  const { reader } = req.body;
  const db = readDb();
  db.chats = db.chats || [];
  const rawId = req.params.clientId;

  const chat = db.chats[findChatIndex(db, rawId).index];
  if (chat) {
    if (reader === "admin") {
      chat.unreadAdmin = 0;
    } else {
      chat.unreadClient = 0;
      if (Array.isArray(chat.clientNotifications)) {
        chat.clientNotifications = chat.clientNotifications.map((n) => ({ ...n, read: true }));
      }
    }
    writeDb(db);
  }
  res.json({ success: true });
});

// 5b. Mark client notifications as read
app.post("/api/chats/:clientId/notifications/read", (req, res) => {
  const { notificationId } = req.body || {};
  const db = readDb();
  db.chats = db.chats || [];
  const rawId = req.params.clientId;
  const chat = db.chats[findChatIndex(db, rawId).index];
  if (chat) {
    chat.clientNotifications = Array.isArray(chat.clientNotifications) ? chat.clientNotifications : [];
    chat.clientNotifications = chat.clientNotifications.map((n) =>
      !notificationId || n.id === notificationId ? { ...n, read: true } : n
    );
    const remaining = chat.clientNotifications.filter((n) => !n.read).length;
    if (!notificationId || remaining === 0) {
      chat.unreadClient = 0;
    }
    writeDb(db);
    return res.json({ success: true, unreadClient: chat.unreadClient || 0, unreadNotifications: remaining });
  }
  res.json({ success: true, unreadClient: 0, unreadNotifications: 0 });
});

// 6. Update typing status
app.post("/api/chats/:clientId/typing", (req, res) => {
  const cleanId = normalizeChatId(req.params.clientId);
  const { sender, isTyping } = req.body;
  if (!chatTypingState[cleanId]) {
    chatTypingState[cleanId] = { clientTypingUntil: 0, adminTypingUntil: 0 };
  }
  const duration = isTyping ? 4000 : 0;
  if (sender === "admin") {
    chatTypingState[cleanId].adminTypingUntil = isTyping ? Date.now() + duration : 0;
  } else {
    chatTypingState[cleanId].clientTypingUntil = isTyping ? Date.now() + duration : 0;
  }
  res.json({ success: true });
});

// 7. Get typing status
/* ── Position en direct du client (pendant qu'il utilise l'application) ─────────
   Seule la dernière position est conservée ; elle expire côté serveur et est effacée à l'arrêt. */
const LIVE_DURATIONS = [15, 60, 120];
const publicLiveState = (l) => (l ? { active: true, expiresAt: l.expiresAt, updatedAt: l.updatedAt } : null);
function liveLocationState(thread) {
  const live = thread && thread.liveLocation;
  if (!live || !live.active) return null;
  if (live.expiresAt && Date.parse(live.expiresAt) <= Date.now()) {
    thread.liveLocation = { active: false, stoppedAt: live.expiresAt, reason: "expired" };
    return null;
  }
  return live;
}

app.post("/api/chats/:clientId/live-location", (req, res) => {
  const lat = Number(req.body.lat), lng = Number(req.body.lng), accuracy = Number(req.body.accuracy) || null;
  if (!Number.isFinite(lat) || !Number.isFinite(lng) || Math.abs(lat) > 90 || Math.abs(lng) > 180) {
    return res.status(400).json({ error: "Position invalide." });
  }
  const db = readDb();
  db.chats = db.chats || [];
  const idx = findChatIndex(db, req.params.clientId, { guestId: req.body.guestId }).index;
  const now = new Date();
  let thread = idx === -1 ? null : db.chats[idx];
  if (!thread) {
    thread = {
      id: normalizeChatId(req.params.clientId), clientId: req.params.clientId,
      clientName: String(req.body.name || "Client").slice(0, 120), clientPhone: String(req.body.phone || "").slice(0, 40),
      clientEmail: String(req.body.email || "").slice(0, 120), unreadAdmin: 0, unreadClient: 0,
      createdAt: now.toISOString(), messages: []
    };
    db.chats.unshift(thread);
  }
  let live = liveLocationState(thread);
  const starting = !live;
  if (starting) {
    const minutes = LIVE_DURATIONS.includes(Number(req.body.durationMinutes)) ? Number(req.body.durationMinutes) : 60;
    const expiresAt = new Date(now.getTime() + minutes * 60000);
    live = { active: true, startedAt: now.toISOString(), expiresAt: expiresAt.toISOString() };
    const hhmm = expiresAt.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit", timeZone: "Africa/Douala" });
    const msg = {
      id: `msg-${Date.now()}-${Math.floor(Math.random() * 1000)}`, sender: "client",
      senderName: thread.clientName || "Client", type: "live_location",
      text: `📍 Position partagée en direct (jusqu'à ${hhmm})`, timestamp: now.toISOString()
    };
    thread.messages = thread.messages || [];
    thread.messages.push(msg);
    thread.lastMessage = msg.text;
    thread.lastMessageAt = msg.timestamp;
    thread.unreadAdmin = (thread.unreadAdmin || 0) + 1;
  } else if (live.updatedAt && now - Date.parse(live.updatedAt) < 5000) {
    return res.json({ success: true, live: publicLiveState(live), throttled: true });   // au plus une mise à jour toutes les 5 s
  }
  live.lat = Math.round(lat * 1e6) / 1e6;
  live.lng = Math.round(lng * 1e6) / 1e6;
  live.accuracy = accuracy ? Math.round(accuracy) : null;
  live.updatedAt = now.toISOString();
  thread.liveLocation = live;
  if (!writeDb(db)) return res.status(500).json({ error: "Position non enregistrée." });
  if (starting) {
    notifyAdminOfClientMessage({
      kind: "chat", name: thread.clientName || "", phone: thread.clientPhone || "", email: thread.clientEmail || "",
      text: "📍 Le client partage sa position en direct", ref: thread.id, threadId: thread.id, accountNumber: thread.clientId
    });
  }
  res.json({ success: true, live: publicLiveState(live) });
});

function stopLiveLocation(req, res) {
  const db = readDb();
  const idx = findChatIndex(db, req.params.clientId, { guestId: (req.body || {}).guestId }).index;
  if (idx === -1) return res.status(404).json({ error: "Conversation introuvable." });
  const thread = db.chats[idx];
  const live = liveLocationState(thread);
  thread.liveLocation = { active: false, stoppedAt: new Date().toISOString(), reason: "stopped" };   // coordonnées effacées
  if (live) {
    thread.messages = thread.messages || [];
    thread.messages.push({
      id: `msg-${Date.now()}-${Math.floor(Math.random() * 1000)}`, sender: "client", senderName: thread.clientName || "Client",
      type: "live_location_stop", text: "📍 Partage de position arrêté", timestamp: new Date().toISOString()
    });
  }
  writeDb(db);
  res.json({ success: true });
}
app.delete("/api/chats/:clientId/live-location", stopLiveLocation);
app.post("/api/chats/:clientId/live-location/stop", express.text({ type: "*/*" }), (req, res) => {
  if (typeof req.body === "string") { try { req.body = JSON.parse(req.body || "{}"); } catch (_) { req.body = {}; } }
  stopLiveLocation(req, res);
});

app.get("/api/chats/:clientId/typing", (req, res) => {
  const cleanId = normalizeChatId(req.params.clientId);
  const state = chatTypingState[cleanId] || { clientTypingUntil: 0, adminTypingUntil: 0 };
  const now = Date.now();
  res.json({
    clientTyping: state.clientTypingUntil > now,
    adminTyping: state.adminTypingUntil > now
  });
});

// 8. CRUD: Edit / Update message
app.patch("/api/chats/:clientId/messages/:msgId", (req, res) => {
  const cleanId = normalizeChatId(req.params.clientId);
  const rawId = req.params.clientId;
  const msgId = req.params.msgId;
  const { text } = req.body;
  if (!text || !text.trim()) {
    return res.status(400).json({ error: "Le texte ne peut pas être vide." });
  }

  const db = readDb();
  db.chats = db.chats || [];
  const chat = db.chats[findChatIndex(db, rawId).index];
  if (!chat || !chat.messages) {
    return res.status(404).json({ error: "Conversation introuvable." });
  }

  const msg = chat.messages.find((m) => m.id === msgId);
  if (!msg) {
    return res.status(404).json({ error: "Message introuvable." });
  }

  msg.text = text.trim();
  msg.isEdited = true;
  msg.editedAt = new Date().toISOString();
  chat.lastMessage = msg.text;
  writeDb(db);
  res.json({ success: true, message: msg });
});

// 9. CRUD: Delete message (soft delete with Super Admin audit preservation)
app.delete("/api/chats/:clientId/messages/:msgId", (req, res) => {
  const cleanId = normalizeChatId(req.params.clientId);
  const rawId = req.params.clientId;
  const msgId = req.params.msgId;

  const db = readDb();
  db.chats = db.chats || [];
  const chat = db.chats[findChatIndex(db, rawId).index];
  if (!chat || !chat.messages) {
    return res.status(404).json({ error: "Conversation introuvable." });
  }

  const msg = chat.messages.find((m) => m.id === msgId);
  if (!msg) {
    return res.status(404).json({ error: "Message introuvable." });
  }

  const now = new Date().toISOString();
  if (!msg.isDeleted) {
    msg.originalText = msg.originalText || msg.text || "";
    if (msg.attachment && !msg.originalAttachment) {
      msg.originalAttachment = msg.attachment;
    }
  }
  const deletedBy = (req.body && req.body.deletedBy) || (msg.sender === "admin" ? "admin" : "client");
  const deletedByName = (req.body && req.body.deletedByName)
    || (deletedBy === "client" ? (chat.clientName || msg.senderName || "Client") : (msg.senderName || "Administration"));

  msg.isDeleted = true;
  msg.text = "Ce message a été supprimé.";
  msg.attachment = null;
  msg.deletedBy = deletedBy;
  msg.deletedByName = deletedByName;
  msg.deletedAt = now;

  db.deletedMessagesAudit = db.deletedMessagesAudit || [];
  db.deletedMessagesAudit.unshift({
    id: msg.id,
    chatId: chat.id || chat.clientId,
    clientId: chat.clientId || chat.id,
    clientName: chat.clientName || "Client",
    clientPhone: chat.clientPhone || "",
    sender: msg.sender || "client",
    senderName: msg.senderName || chat.clientName || "Client",
    originalText: msg.originalText || "",
    originalAttachment: msg.originalAttachment || null,
    deletedBy,
    deletedByName,
    deletedAt: now,
    sentAt: msg.timestamp || now,
    reason: "message_deleted"
  });
  if (db.deletedMessagesAudit.length > 2000) {
    db.deletedMessagesAudit.length = 2000;
  }

  writeDb(db);
  res.json({ success: true, message: sanitizeMessageForClient(msg) });
});

// 10. CRUD: Clear / Delete thread (archives messages for Super Admin audit)
app.delete("/api/chats/:clientId", (req, res) => {
  const cleanId = normalizeChatId(req.params.clientId);
  const rawId = req.params.clientId;
  const db = readDb();
  db.chats = db.chats || [];

  const chatIndex = findChatIndex(db, rawId).index;
  if (chatIndex !== -1) {
    const chat = db.chats[chatIndex];
    const now = new Date().toISOString();
    const msgs = stripWelcomeMessages(chat.messages || []);
    if (msgs.length > 0) {
      db.deletedMessagesAudit = db.deletedMessagesAudit || [];
      msgs.forEach((m) => {
        db.deletedMessagesAudit.unshift({
          id: m.id,
          chatId: chat.id || chat.clientId,
          clientId: chat.clientId || chat.id,
          clientName: chat.clientName || "Client",
          clientPhone: chat.clientPhone || "",
          sender: m.sender || "client",
          senderName: m.senderName || chat.clientName || "Client",
          originalText: m.originalText || m.text || "",
          originalAttachment: m.originalAttachment || m.attachment || null,
          deletedBy: (req.body && req.body.deletedBy) || "admin",
          deletedByName: (req.body && req.body.deletedByName) || "Administration",
          deletedAt: now,
          sentAt: m.timestamp || now,
          reason: "thread_deleted"
        });
      });
      if (db.deletedMessagesAudit.length > 2000) {
        db.deletedMessagesAudit.length = 2000;
      }
    }
    db.chats.splice(chatIndex, 1);
    writeDb(db);
  }
  res.json({ success: true });
});

/* ==========================================================================
   NEWSLETTER
   ========================================================================== */

app.get("/api/newsletter", authenticateToken, (req, res) => {
  const db = readDb();
  res.json(db.subscribers || []);
});

app.post("/api/newsletter", (req, res) => {
  const { email } = req.body;
  if (!email || !email.includes("@")) {
    return res.status(400).json({ error: "Adresse email invalide." });
  }
  const db = readDb();
  db.subscribers = db.subscribers || [];
  if (!db.subscribers.some((s) => s.email.toLowerCase() === email.toLowerCase())) {
    db.subscribers.unshift({ email, subscribedAt: new Date().toISOString() });
    writeDb(db);
  }
  res.json({ success: true, message: "Inscription réussie à la newsletter 3M Services." });
});

/* ==========================================================================
   LOCATIONS (CAMEROON PICK-UP & DROP-OFF)
   ========================================================================== */

app.get("/api/locations", (req, res) => {
  const db = readDb();
  res.json(db.locations || { pickup: [], dropoff: [] });
});

app.post("/api/locations/pickup", authenticateToken, (req, res) => {
  const { name, city } = req.body;
  if (!name) {
    return res.status(400).json({ error: "Le nom du lieu est requis." });
  }
  const db = readDb();
  db.locations = db.locations || { pickup: [], dropoff: [] };
  const newLoc = {
    id: `pk-${Date.now()}`,
    name: name.trim(),
    city: city ? city.trim() : "Cameroun",
    active: true
  };
  db.locations.pickup.push(newLoc);
  writeDb(db);
  res.status(201).json(newLoc);
});

app.put("/api/locations/pickup/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.locations = db.locations || { pickup: [], dropoff: [] };
  const index = (db.locations.pickup || []).findIndex((l) => l.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Lieu introuvable." });
  }
  db.locations.pickup[index] = { ...db.locations.pickup[index], ...req.body, id: req.params.id };
  writeDb(db);
  res.json(db.locations.pickup[index]);
});

app.delete("/api/locations/pickup/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.locations = db.locations || { pickup: [], dropoff: [] };
  db.locations.pickup = (db.locations.pickup || []).filter((l) => l.id !== req.params.id);
  writeDb(db);
  res.json({ success: true, message: "Lieu de prise en charge supprimé." });
});

app.post("/api/locations/dropoff", authenticateToken, (req, res) => {
  const { name, city } = req.body;
  if (!name) {
    return res.status(400).json({ error: "Le nom du lieu est requis." });
  }
  const db = readDb();
  db.locations = db.locations || { pickup: [], dropoff: [] };
  const newLoc = {
    id: `dp-${Date.now()}`,
    name: name.trim(),
    city: city ? city.trim() : "Cameroun",
    active: true
  };
  db.locations.dropoff.push(newLoc);
  writeDb(db);
  res.status(201).json(newLoc);
});

app.put("/api/locations/dropoff/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.locations = db.locations || { pickup: [], dropoff: [] };
  const index = (db.locations.dropoff || []).findIndex((l) => l.id === req.params.id);
  if (index === -1) {
    return res.status(404).json({ error: "Lieu introuvable." });
  }
  db.locations.dropoff[index] = { ...db.locations.dropoff[index], ...req.body, id: req.params.id };
  writeDb(db);
  res.json(db.locations.dropoff[index]);
});

app.delete("/api/locations/dropoff/:id", authenticateToken, (req, res) => {
  const db = readDb();
  db.locations = db.locations || { pickup: [], dropoff: [] };
  db.locations.dropoff = (db.locations.dropoff || []).filter((l) => l.id !== req.params.id);
  writeDb(db);
  res.json({ success: true, message: "Lieu de restitution supprimé." });
});

/* ==========================================================================
   VISITOR CHECK-IN & CUSTOMER LOCATION TRACKING ROUTES
   ========================================================================== */

app.get("/api/visitors", (req, res) => {
  const db = readDb();
  res.json(db.visitors || []);
});

app.post("/api/visitors", (req, res) => {
  const { name, phone, location, city, address, email, page } = req.body || {};
  if (!name || !phone || !(location || city || address)) {
    return res.status(400).json({ error: "Nom, numéro et localisation requis." });
  }
  const db = readDb();
  db.visitors = db.visitors || [];
  db.customers = db.customers || [];

  const nowIso = new Date().toISOString();
  const cleanPhoneDigits = String(phone).replace(/[^0-9]/g, "");
  const cleanLoc = String(location || address || city).trim();
  const cleanCity = String(city || cleanLoc || "Yaoundé").trim();

  let visitor = db.visitors.find((v) => {
    const d = String(v.phone || "").replace(/[^0-9]/g, "");
    return (cleanPhoneDigits.length >= 8 && d.endsWith(cleanPhoneDigits.slice(-8))) ||
      (v.name && v.name.toLowerCase() === String(name).trim().toLowerCase());
  });

  if (visitor) {
    visitor.name = String(name).trim();
    visitor.phone = String(phone).trim();
    visitor.location = cleanLoc;
    visitor.city = cleanCity;
    visitor.email = email || visitor.email || "";
    visitor.lastPage = page || visitor.lastPage || "/";
    visitor.visitCount = (visitor.visitCount || 1) + 1;
    visitor.lastVisitedAt = nowIso;
  } else {
    visitor = {
      id: `VIS-${Date.now().toString().slice(-6)}`,
      name: String(name).trim(),
      phone: String(phone).trim(),
      location: cleanLoc,
      city: cleanCity,
      email: email || "",
      lastPage: page || "/",
      visitCount: 1,
      createdAt: nowIso,
      lastVisitedAt: nowIso
    };
    db.visitors.unshift(visitor);
  }

  let customer = db.customers.find((c) => {
    const d = String(c.phone || "").replace(/[^0-9]/g, "");
    return cleanPhoneDigits.length >= 8 && d.endsWith(cleanPhoneDigits.slice(-8));
  });
  if (customer) {
    customer.name = visitor.name;
    customer.phone = visitor.phone;
    customer.address = cleanLoc;
    customer.city = cleanCity;
  } else {
    db.customers.unshift({
      id: `CUST-${Date.now().toString().slice(-6)}`,
      accountNumber: `3M-CLI-${Math.floor(1000 + Math.random() * 9000)}`,
      name: visitor.name,
      phone: visitor.phone,
      email: visitor.email,
      city: cleanCity,
      address: cleanLoc,
      type: "Visiteur Site VIP",
      tier: "Bronze VIP",
      status: "Actif VIP",
      createdAt: nowIso
    });
  }

  writeDb(db);
  res.status(200).json({ status: "ok", visitor });
});

/* ==========================================================================
   3M SERVICES — AUTOMATIC VISITOR RECOGNITION & IDENTITY ENRICHMENT
   Privacy-conscious, first-party cookie recognition, progressive enrichment,
   OTP phone verification, secure account linking & admin audit history.
   ========================================================================== */

const VISITOR_COOKIE_NAME = "3m_visitor_id";
const VISITOR_RETENTION_DAYS = 90;

const VISITOR_STATE_RANK = {
  anonymous_visitor: 1,
  returning_visitor: 2,
  identified_unverified: 3,
  phone_verified_client: 4,
  authenticated_client: 5,
};

function parseCookies(req) {
  const out = {};
  const raw = req.headers.cookie || "";
  raw.split(";").forEach((part) => {
    const idx = part.indexOf("=");
    if (idx > 0) {
      const k = part.slice(0, idx).trim();
      const v = part.slice(idx + 1).trim();
      try {
        out[k] = decodeURIComponent(v);
      } catch (_) {
        out[k] = v;
      }
    }
  });
  return out;
}

function parseMinimalDeviceMetadata(req, bodyMeta = {}) {
  const ua = String(req.headers["user-agent"] || "");
  const acceptLang = String(req.headers["accept-language"] || "").split(",")[0] || "";
  let deviceCategory = "desktop";
  if (/ipad|tablet|playbook|silk/i.test(ua)) deviceCategory = "tablet";
  else if (/mobile|iphone|ipod|android.*mobile|windows phone/i.test(ua)) deviceCategory = "mobile";

  let browser = "Autre";
  if (/Edg\//i.test(ua)) browser = "Edge";
  else if (/OPR\/|Opera/i.test(ua)) browser = "Opera";
  else if (/Chrome\//i.test(ua) && !/Chromium/i.test(ua)) browser = "Chrome";
  else if (/Safari\//i.test(ua) && !/Chrome/i.test(ua)) browser = "Safari";
  else if (/Firefox\//i.test(ua)) browser = "Firefox";

  let os = "Autre";
  if (/Windows/i.test(ua)) os = "Windows";
  else if (/iPhone|iPad|iPod/i.test(ua)) os = "iOS";
  else if (/Android/i.test(ua)) os = "Android";
  else if (/Mac OS X|Macintosh/i.test(ua)) os = "macOS";
  else if (/Linux/i.test(ua)) os = "Linux";

  return {
    deviceCategory,
    browser,
    os,
    language: String(bodyMeta.language || acceptLang || "fr").slice(0, 16),
    timezone: String(bodyMeta.timezone || "Africa/Douala").slice(0, 64),
    approxLocation: String(bodyMeta.approxLocation || "").trim().slice(0, 80),
  };
}

function upgradeVisitorState(profile, nextState) {
  const curRank = VISITOR_STATE_RANK[profile.state] || 0;
  const nextRank = VISITOR_STATE_RANK[nextState] || 0;
  if (nextRank > curRank) {
    profile.state = nextState;
  }
}

function setIdentityAttribute(profile, field, value, source, verificationStatus, actor = "visitor") {
  const cleanVal = typeof value === "string" ? value.trim() : value;
  if (!cleanVal) return { updated: false, reason: "empty" };
  profile.identityAttributes = profile.identityAttributes || {};
  profile.profileHistory = profile.profileHistory || [];
  const existing = profile.identityAttributes[field];

  // Strict privacy & integrity rule: never overwrite a verified attribute with a suggested/unverified value
  if (
    existing &&
    existing.verificationStatus === "verified" &&
    verificationStatus !== "verified" &&
    actor !== "admin_correction"
  ) {
    return { updated: false, reason: "protected_verified" };
  }

  const nowIso = new Date().toISOString();
  const prevVal = existing ? existing.value : "";
  if (prevVal === cleanVal && existing && existing.verificationStatus === verificationStatus) {
    return { updated: false, reason: "unchanged" };
  }

  profile.identityAttributes[field] = {
    value: cleanVal,
    source: source || "manual",
    verificationStatus: verificationStatus || "unverified",
    updatedAt: nowIso,
  };
  profile.profileHistory.unshift({
    timestamp: nowIso,
    actor,
    action: existing ? "attribute_updated" : "attribute_added",
    field,
    oldValue: prevVal,
    newValue: cleanVal,
    source: source || "manual",
    verificationStatus: verificationStatus || "unverified",
  });
  profile.profileHistory = profile.profileHistory.slice(0, 60);
  return { updated: true };
}

function pruneExpiredAnonymousVisitors(db) {
  if (!Array.isArray(db.visitorProfiles)) return;
  const nowMs = Date.now();
  db.visitorProfiles = db.visitorProfiles.filter((vp) => {
    if (!vp) return false;
    if (vp.clientId || vp.state === "authenticated_client" || vp.state === "phone_verified_client") return true;
    if (!vp.retentionExpiresAt) return true;
    return new Date(vp.retentionExpiresAt).getTime() > nowMs;
  });
}

function sanitizeVisitorForClient(vp, hasPreviousChat = false) {
  if (!vp) return null;
  return {
    visitorId: vp.visitorId,
    clientId: vp.clientId || null,
    sessionId: vp.sessionId,
    state: vp.state,
    visitCount: vp.visitCount || 1,
    deviceMetadata: vp.deviceMetadata || {},
    identityAttributes: vp.identityAttributes || {},
    pendingSuggestions: (vp.pendingSuggestions || []).filter((s) => s.status === "pending"),
    consentRecords: vp.consentRecords || [],
    preferences: vp.preferences || {},
    hasPreviousChat,
    lastActivity: vp.lastActivity,
  };
}

app.post("/api/visitors/recognize", (req, res) => {
  const db = readDb();
  db.visitorProfiles = db.visitorProfiles || [];
  pruneExpiredAnonymousVisitors(db);

  const cookies = parseCookies(req);
  const body = req.body || {};
  const incomingId = String(cookies[VISITOR_COOKIE_NAME] || body.visitorId || "").trim();
  const nowIso = new Date().toISOString();
  const expiresIso = new Date(Date.now() + VISITOR_RETENTION_DAYS * 86400 * 1000).toISOString();
  const deviceMetadata = parseMinimalDeviceMetadata(req, body.deviceMetadata || {});

  let profile = incomingId ? db.visitorProfiles.find((v) => v.visitorId === incomingId) : null;
  let isReturning = false;

  if (profile) {
    isReturning = true;
    profile.visitCount = (profile.visitCount || 1) + 1;
    profile.sessionId = `SES-${crypto.randomBytes(6).toString("hex").toUpperCase()}`;
    profile.deviceMetadata = { ...(profile.deviceMetadata || {}), ...deviceMetadata };
    profile.lastPage = String(body.page || profile.lastPage || "/").slice(0, 160);
    profile.lastActivity = nowIso;
    profile.retentionExpiresAt = expiresIso;
    if (profile.state === "anonymous_visitor") {
      upgradeVisitorState(profile, "returning_visitor");
    }
  } else {
    const newId = `VIS-${crypto.randomBytes(8).toString("hex").toUpperCase()}`;
    profile = {
      visitorId: newId,
      clientId: null,
      sessionId: `SES-${crypto.randomBytes(6).toString("hex").toUpperCase()}`,
      state: "anonymous_visitor",
      visitCount: 1,
      deviceMetadata,
      identityAttributes: {},
      pendingSuggestions: [],
      consentRecords: [
        {
          type: "first_party_session",
          granted: true,
          timestamp: nowIso,
          note: "Reconnaissance de session première partie (sans empreinte invasive)",
        },
      ],
      preferences: body.preferences && typeof body.preferences === "object" ? body.preferences : {},
      lastPage: String(body.page || "/").slice(0, 160),
      createdAt: nowIso,
      lastActivity: nowIso,
      retentionExpiresAt: expiresIso,
      profileHistory: [
        {
          timestamp: nowIso,
          actor: "system",
          action: "visitor_created",
          field: "state",
          oldValue: "",
          newValue: "anonymous_visitor",
          source: "system",
          verificationStatus: "unverified",
        },
      ],
    };
    db.visitorProfiles.unshift(profile);
  }

  writeDb(db);

  // Set secure first-party cookie (SameSite=Lax, HttpOnly)
  const isHttps = req.secure || req.headers["x-forwarded-proto"] === "https";
  const cookieParts = [
    `${VISITOR_COOKIE_NAME}=${encodeURIComponent(profile.visitorId)}`,
    "Path=/",
    `Max-Age=${VISITOR_RETENTION_DAYS * 86400}`,
    "SameSite=Lax",
    "HttpOnly",
  ];
  if (isHttps) cookieParts.push("Secure");
  res.setHeader("Set-Cookie", cookieParts.join("; "));

  const chats = db.chats || [];
  const hasPrevChat = chats.some(
    (c) => !c.mergedInto && (c.id === profile.visitorId || c.clientId === profile.visitorId || (profile.clientId && (c.id === profile.clientId || c.clientId === profile.clientId)))
  );

  return res.json({
    ok: true,
    isReturning,
    profile: sanitizeVisitorForClient(profile, hasPrevChat),
  });
});

app.post("/api/visitors/enrich", async (req, res) => {
  const db = readDb();
  db.visitorProfiles = db.visitorProfiles || [];
  db.customers = db.customers || [];

  const cookies = parseCookies(req);
  const body = req.body || {};
  const visitorId = String(cookies[VISITOR_COOKIE_NAME] || body.visitorId || "").trim();
  if (!visitorId) {
    return res.status(400).json({ error: "Identifiant visiteur requis." });
  }

  let profile = db.visitorProfiles.find((v) => v.visitorId === visitorId);
  if (!profile) {
    return res.status(404).json({ error: "Profil visiteur introuvable." });
  }

  const nowIso = new Date().toISOString();
  const { fullName, phone, email, companyName, companyWebsite, consentEnrichment, googleProfile } = body;

  if (typeof consentEnrichment === "boolean") {
    profile.consentRecords = profile.consentRecords || [];
    profile.consentRecords.unshift({
      type: "identity_enrichment",
      granted: consentEnrichment,
      timestamp: nowIso,
      note: consentEnrichment ? "Consentement accordé par le visiteur" : "Enrichissement refusé par le visiteur",
    });
    profile.consentRecords = profile.consentRecords.slice(0, 30);
  }

  // Voluntary manual entries
  if (fullName) setIdentityAttribute(profile, "fullName", fullName, "manual", "unverified", "visitor");
  if (phone) setIdentityAttribute(profile, "phone", phone, "manual", "unverified", "visitor");
  if (email) setIdentityAttribute(profile, "email", email.toLowerCase(), "manual", "unverified", "visitor");
  if (companyName) setIdentityAttribute(profile, "companyName", companyName, "manual", "unverified", "visitor");
  if (companyWebsite) setIdentityAttribute(profile, "companyWebsite", companyWebsite, "manual", "unverified", "visitor");

  // Google OAuth basic profile (only when visitor explicitly chose Google Sign-In)
  if (googleProfile && typeof googleProfile === "object") {
    if (googleProfile.email) {
      setIdentityAttribute(profile, "email", String(googleProfile.email).toLowerCase(), "google_oauth", "verified", "google_oauth");
    }
    if (googleProfile.name) {
      setIdentityAttribute(profile, "fullName", String(googleProfile.name), "google_oauth", "verified", "google_oauth");
    }
    if (googleProfile.avatar) {
      const safeAv = sanitizeAvatar(googleProfile.avatar);
      if (safeAv) setIdentityAttribute(profile, "avatar", safeAv, "google_oauth", "verified", "google_oauth");
    }
  }

  // Match against existing client records (phone or email) without auto-verifying
  const phoneDigits = String(phone || "").replace(/[^0-9]/g, "");
  const cleanEmail = String(email || "").trim().toLowerCase();
  let matchedCustomer = null;
  if (phoneDigits.length >= 8 || cleanEmail) {
    matchedCustomer = db.customers.find((c) => {
      const cDigits = String(c.phone || "").replace(/[^0-9]/g, "");
      const cEmail = String(c.email || "").trim().toLowerCase();
      return (
        (phoneDigits.length >= 8 && cDigits.length >= 8 && cDigits.slice(-8) === phoneDigits.slice(-8)) ||
        (cleanEmail && cEmail && cEmail === cleanEmail)
      );
    });
  }

  profile.pendingSuggestions = profile.pendingSuggestions || [];
  if (matchedCustomer && matchedCustomer.name && !profile.identityAttributes.fullName?.value) {
    const existsPending = profile.pendingSuggestions.some(
      (s) => s.field === "fullName" && s.value === matchedCustomer.name && s.status === "pending"
    );
    if (!existsPending) {
      profile.pendingSuggestions.push({
        id: `SUG-${crypto.randomBytes(4).toString("hex").toUpperCase()}`,
        field: "fullName",
        value: matchedCustomer.name,
        source: "existing_client_match",
        verificationStatus: "suggested",
        createdAt: nowIso,
        status: "pending",
      });
    }
  }

  // Optional legally configured Caller-ID provider (ONLY if explicitly configured via env var + visitor consented)
  if (consentEnrichment === true && phoneDigits.length >= 8 && process.env.CALLER_ID_PROVIDER_URL) {
    try {
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 3000);
      const url = `${process.env.CALLER_ID_PROVIDER_URL}?phone=${encodeURIComponent(phone)}`;
      const headers = {};
      if (process.env.CALLER_ID_PROVIDER_KEY) {
        headers["Authorization"] = `Bearer ${process.env.CALLER_ID_PROVIDER_KEY}`;
      }
      const resp = await fetch(url, { headers, signal: controller.signal });
      clearTimeout(timeout);
      if (resp.ok) {
        const providerData = await resp.json();
        if (providerData && providerData.suggestedName) {
          profile.pendingSuggestions.push({
            id: `SUG-${crypto.randomBytes(4).toString("hex").toUpperCase()}`,
            field: "fullName",
            value: String(providerData.suggestedName).trim().slice(0, 80),
            source: "caller_id_provider",
            verificationStatus: "suggested",
            createdAt: nowIso,
            status: "pending",
          });
        }
      }
    } catch (_) {
      // Never fabricate identity data on provider error
    }
  }

  if (fullName || phone || email) {
    upgradeVisitorState(profile, "identified_unverified");
  }
  profile.lastActivity = nowIso;
  writeDb(db);

  return res.json({
    ok: true,
    matchedExistingClient: Boolean(matchedCustomer),
    profile: sanitizeVisitorForClient(profile),
  });
});

app.post("/api/visitors/attributes/respond", (req, res) => {
  const db = readDb();
  db.visitorProfiles = db.visitorProfiles || [];
  const cookies = parseCookies(req);
  const { visitorId: bodyVid, suggestionId, action, editedValue } = req.body || {};
  const visitorId = String(cookies[VISITOR_COOKIE_NAME] || bodyVid || "").trim();
  const profile = db.visitorProfiles.find((v) => v.visitorId === visitorId);
  if (!profile) return res.status(404).json({ error: "Profil visiteur introuvable." });

  const sug = (profile.pendingSuggestions || []).find((s) => s.id === suggestionId && s.status === "pending");
  if (!sug) return res.status(404).json({ error: "Suggestion introuvable." });

  const nowIso = new Date().toISOString();
  if (action === "confirm") {
    sug.status = "confirmed";
    setIdentityAttribute(profile, sug.field, sug.value, sug.source, "unverified", "visitor_confirmed");
  } else if (action === "edit" && editedValue) {
    sug.status = "confirmed";
    setIdentityAttribute(profile, sug.field, String(editedValue).trim(), "manual", "unverified", "visitor_edited");
  } else if (action === "reject") {
    sug.status = "rejected";
    profile.profileHistory = profile.profileHistory || [];
    profile.profileHistory.unshift({
      timestamp: nowIso,
      actor: "visitor",
      action: "suggestion_rejected",
      field: sug.field,
      oldValue: sug.value,
      newValue: "",
      source: sug.source,
      verificationStatus: "suggested",
    });
  } else {
    return res.status(400).json({ error: "Action invalide (confirm, edit ou reject)." });
  }

  profile.lastActivity = nowIso;
  writeDb(db);
  return res.json({ ok: true, profile: sanitizeVisitorForClient(profile) });
});

app.post("/api/visitors/otp/request", (req, res) => {
  const db = readDb();
  db.visitorProfiles = db.visitorProfiles || [];
  const cookies = parseCookies(req);
  const { visitorId: bodyVid, phone } = req.body || {};
  const visitorId = String(cookies[VISITOR_COOKIE_NAME] || bodyVid || "").trim();
  const cleanPhone = String(phone || "").trim();
  if (!visitorId || cleanPhone.replace(/[^0-9]/g, "").length < 8) {
    return res.status(400).json({ error: "Numéro de téléphone valide requis." });
  }
  const profile = db.visitorProfiles.find((v) => v.visitorId === visitorId);
  if (!profile) return res.status(404).json({ error: "Profil visiteur introuvable." });

  const code = String(crypto.randomInt(100000, 999999));
  const salt = crypto.randomBytes(8).toString("hex");
  const hash = crypto.scryptSync(code, salt, 32).toString("hex");
  const expiresAt = new Date(Date.now() + 10 * 60 * 1000).toISOString();

  profile.phoneOtp = {
    phone: cleanPhone,
    salt,
    hash,
    expiresAt,
    attempts: 0,
  };
  setIdentityAttribute(profile, "phone", cleanPhone, "manual", "unverified", "visitor");
  profile.lastActivity = new Date().toISOString();
  writeDb(db);

  // In production, integrate SMS/WhatsApp provider via env; never leak code if SMS_PROVIDER_URL is configured
  const payload = {
    ok: true,
    expiresInSeconds: 600,
    message: "Code de vérification OTP généré pour votre numéro.",
  };
  if (!process.env.SMS_PROVIDER_URL) {
    payload.devHintCode = code;
  }
  return res.json(payload);
});

app.post("/api/visitors/otp/verify", (req, res) => {
  const db = readDb();
  db.visitorProfiles = db.visitorProfiles || [];
  db.customers = db.customers || [];
  const cookies = parseCookies(req);
  const { visitorId: bodyVid, code } = req.body || {};
  const visitorId = String(cookies[VISITOR_COOKIE_NAME] || bodyVid || "").trim();
  const profile = db.visitorProfiles.find((v) => v.visitorId === visitorId);
  if (!profile || !profile.phoneOtp) {
    return res.status(400).json({ error: "Aucune demande OTP active." });
  }
  if (new Date(profile.phoneOtp.expiresAt).getTime() < Date.now()) {
    delete profile.phoneOtp;
    writeDb(db);
    return res.status(400).json({ error: "Code OTP expiré. Veuillez en demander un nouveau." });
  }
  if ((profile.phoneOtp.attempts || 0) >= 5) {
    delete profile.phoneOtp;
    writeDb(db);
    return res.status(429).json({ error: "Trop de tentatives. Demandez un nouveau code OTP." });
  }

  const candidateHash = crypto.scryptSync(String(code || "").trim(), profile.phoneOtp.salt, 32).toString("hex");
  const match = crypto.timingSafeEqual(Buffer.from(candidateHash, "hex"), Buffer.from(profile.phoneOtp.hash, "hex"));
  if (!match) {
    profile.phoneOtp.attempts = (profile.phoneOtp.attempts || 0) + 1;
    writeDb(db);
    return res.status(400).json({ error: "Code OTP incorrect." });
  }

  const verifiedPhone = profile.phoneOtp.phone;
  delete profile.phoneOtp;
  setIdentityAttribute(profile, "phone", verifiedPhone, "otp_sms", "verified", "otp_verification");
  upgradeVisitorState(profile, "phone_verified_client");

  // Assign permanent Client ID only upon verified identification
  if (!profile.clientId) {
    const phoneDigits = verifiedPhone.replace(/[^0-9]/g, "");
    let existing = db.customers.find((c) => {
      const d = String(c.phone || "").replace(/[^0-9]/g, "");
      return phoneDigits.length >= 8 && d.length >= 8 && d.slice(-8) === phoneDigits.slice(-8);
    });
    if (existing) {
      profile.clientId = existing.accountNumber || existing.id;
      existing.phoneVerified = true;
      existing.visitorId = profile.visitorId;
      existing.visitorState = profile.state;
    } else {
      const acct = `3M-CLI-${Math.floor(100000 + Math.random() * 900000)}`;
      profile.clientId = acct;
      db.customers.unshift({
        id: acct,
        accountNumber: acct,
        name: profile.identityAttributes?.fullName?.value || "Client Vérifié 3M",
        phone: verifiedPhone,
        email: profile.identityAttributes?.email?.value || "",
        phoneVerified: true,
        visitorId: profile.visitorId,
        visitorState: profile.state,
        status: "Actif VIP",
        createdAt: new Date().toISOString(),
      });
    }
  }

  profile.lastActivity = new Date().toISOString();
  writeDb(db);
  return res.json({ ok: true, clientId: profile.clientId, profile: sanitizeVisitorForClient(profile) });
});

app.post("/api/visitors/link-account", (req, res) => {
  const db = readDb();
  db.visitorProfiles = db.visitorProfiles || [];
  db.customers = db.customers || [];
  db.chats = db.chats || [];

  const cookies = parseCookies(req);
  const { visitorId: bodyVid, clientId, accountNumber, email, name, phone, avatar, provider } = req.body || {};
  const visitorId = String(cookies[VISITOR_COOKIE_NAME] || bodyVid || "").trim();
  const targetClientId = String(accountNumber || clientId || "").trim();

  if (!visitorId || !targetClientId) {
    return res.status(400).json({ error: "visitorId et clientId requis pour l'association." });
  }

  let profile = db.visitorProfiles.find((v) => v.visitorId === visitorId);
  const nowIso = new Date().toISOString();
  if (!profile) {
    profile = {
      visitorId,
      clientId: targetClientId,
      sessionId: `SES-${crypto.randomBytes(6).toString("hex").toUpperCase()}`,
      state: "authenticated_client",
      visitCount: 1,
      deviceMetadata: parseMinimalDeviceMetadata(req),
      identityAttributes: {},
      pendingSuggestions: [],
      consentRecords: [],
      createdAt: nowIso,
      lastActivity: nowIso,
      profileHistory: [],
    };
    db.visitorProfiles.unshift(profile);
  }

  profile.clientId = targetClientId;
  upgradeVisitorState(profile, "authenticated_client");

  const src = provider === "google" ? "google_oauth" : "authenticated_account";
  if (name) setIdentityAttribute(profile, "fullName", name, src, "verified", "account_link");
  if (email) setIdentityAttribute(profile, "email", String(email).toLowerCase(), src, "verified", "account_link");
  if (phone) setIdentityAttribute(profile, "phone", phone, src, "verified", "account_link");
  const safeAvatar = sanitizeAvatar(avatar);
  if (safeAvatar) setIdentityAttribute(profile, "avatar", safeAvatar, src, "verified", "account_link");

  // Attach visitor metadata to customer record (avoiding duplicate customer records)
  const customer = db.customers.find(
    (c) =>
      String(c.accountNumber || "").toUpperCase() === targetClientId.toUpperCase() ||
      String(c.id || "").toUpperCase() === targetClientId.toUpperCase() ||
      (email && String(c.email || "").toLowerCase() === String(email).toLowerCase())
  );
  if (customer) {
    customer.visitorId = visitorId;
    customer.visitorState = "authenticated_client";
    customer.identityAttributes = profile.identityAttributes;
    if (safeAvatar) customer.avatar = safeAvatar;
  }

  // Merge any temporary guest/duplicate chats (by visitorId, email, or phone) into one canonical client thread
  const merged = findChatIndex(db, targetClientId, {
    guestId: visitorId,
    visitorId,
    email,
    phone,
  });
  let clientChat = merged.index !== -1 ? db.chats[merged.index] : null;
  if (clientChat) {
    clientChat.visitorId = visitorId;
    clientChat.visitorState = "authenticated_client";
    if (safeAvatar) clientChat.clientAvatar = safeAvatar;
    if (name) clientChat.clientName = name;
    if (email) clientChat.clientEmail = String(email).toLowerCase();
    if (phone) clientChat.clientPhone = phone;
  }

  profile.lastActivity = nowIso;
  writeDb(db);
  return res.json({ ok: true, profile: sanitizeVisitorForClient(profile, Boolean(clientChat)) });
});

app.post("/api/admin/visitors/:id/correct", (req, res) => {
  const db = readDb();
  db.visitorProfiles = db.visitorProfiles || [];
  const target = String(req.params.id || "").trim();
  const { field, value, verified, actor } = req.body || {};
  const allowedFields = ["fullName", "phone", "email", "companyName", "companyWebsite"];
  if (!allowedFields.includes(field) || !value) {
    return res.status(400).json({ error: "Champ ou valeur invalide." });
  }
  const profile = db.visitorProfiles.find((v) => v.visitorId === target || v.clientId === target);
  if (!profile) return res.status(404).json({ error: "Profil visiteur introuvable." });

  setIdentityAttribute(
    profile,
    field,
    String(value).trim(),
    "admin_manual",
    verified ? "verified" : "unverified",
    actor ? `admin:${actor}` : "admin_correction"
  );
  profile.lastActivity = new Date().toISOString();
  writeDb(db);
  return res.json({ ok: true, profile });
});

/* ==========================================================================
   PRODUCTION STATIC ASSETS & WEB APP SERVING
   ========================================================================== */

const buildPath = path.join(__dirname, "../build");
if (fs.existsSync(buildPath)) {
  app.use(express.static(buildPath));
  app.get("*", (req, res, next) => {
    if (req.url.startsWith("/api") || req.url.startsWith("/uploads")) {
      return next();
    }
    res.sendFile(path.join(buildPath, "index.html"));
  });
}

/* ==========================================================================
   START SERVER
   ========================================================================== */

// Erreurs non gérées : réponse JSON propre (ex. 503 si db.json est momentanément illisible)
// eslint-disable-next-line no-unused-vars
app.use((err, req, res, next) => {
  console.error(`[${req.method} ${req.originalUrl}]`, err.message);
  res.status(err.status || 500).json({ error: err.status ? err.message : "Erreur serveur, réessayez." });
});

app.listen(PORT, () => {
  console.log(`=======================================================`);
  console.log(` 🚀 3M SERVICES Backend Server running on port ${PORT}`);
  console.log(` 🌐 Health: http://localhost:${PORT}/api/health`);
  console.log(`=======================================================`);
});

module.exports = app;

