import React, { useState } from "react";
import { useTranslation } from "../context/LanguageContext";
import "./GallerySection.css";

const GALLERY_ITEMS = [
  { id: "g1", src: "/images/cars/flotte/prado-vip-front.webp", title: "Toyota Land Cruiser Prado VIP", cat: "suv" },
  { id: "g2", src: "/images/cars/flotte/range-rover-front.webp", title: "Range Rover Prestige", cat: "suv" },
  { id: "g3", src: "/images/cars/flotte/landcruiser.webp", title: "Toyota Land Cruiser V8", cat: "suv" },
  { id: "g4", src: "/images/cars/flotte/prado-offroad-front.webp", title: "Toyota Prado 4x4", cat: "suv" },
  { id: "g5", src: "/images/cars/flotte/berline-front.webp", title: "Berline Executive VIP", cat: "berline" },
  { id: "g6", src: "/images/cars/flotte/pickup-toyota-front.webp", title: "Toyota Hilux Pick-up 4x4", cat: "berline" },
  { id: "g7", src: "/images/cars/flotte/pickup-bleu-front.webp", title: "Pick-up 4x4 Double Cabine", cat: "berline" },
  { id: "g8", src: "/images/cars/flotte/lc79-front.webp", title: "Toyota Land Cruiser 79", cat: "berline" },
  { id: "g9", src: "/images/cars/flotte/hiace-front.webp", title: "Toyota Hiace VIP", cat: "suv" },
  { id: "g10", src: "/images/cars/flotte/range-rover-interior.webp", title: "Intérieur Cuir Prestige", cat: "interior" },
  { id: "g11", src: "/images/cars/flotte/berline-interior.webp", title: "Habitacle Berline VIP", cat: "interior" },
  { id: "g12", src: "/images/cars/flotte/pickup-toyota-interior.webp", title: "Poste de Conduite 4x4", cat: "interior" },
];

function GallerySection() {
  const { lang } = useTranslation();
  const isFr = lang !== "en";
  const [filter, setFilter] = useState("all");
  const [lightboxIdx, setLightboxIdx] = useState(null);

  const visible = filter === "all" ? GALLERY_ITEMS : GALLERY_ITEMS.filter((i) => i.cat === filter);

  const openLightbox = (idx) => setLightboxIdx(idx);
  const closeLightbox = () => setLightboxIdx(null);
  const stepLightbox = (dir) => {
    if (lightboxIdx === null) return;
    setLightboxIdx((lightboxIdx + dir + visible.length) % visible.length);
  };

  return (
    <section id="galerie" className="m3-gallery-section">
      <div className="container">
        <div className="m3-gallery__head">
          <span className="m3-gallery__badge">
            <i className="fa-solid fa-camera"></i> {isFr ? "GALERIE PHOTOS" : "PHOTO GALLERY"}
          </span>
          <h2 className="m3-gallery__title">
            {isFr ? "Galerie 3M SERVICES" : "3M SERVICES Gallery"}
          </h2>
          <p className="m3-gallery__sub">
            {isFr
              ? "Découvrez nos véhicules VIP révisés et prêts pour vos déplacements à Yaoundé, Douala et partout au Cameroun."
              : "Explore our maintained VIP fleet ready for your trips in Yaoundé, Douala, and across Cameroon."}
          </p>

          <div className="m3-gallery__filters" role="tablist" aria-label={isFr ? "Catégories galerie" : "Gallery categories"}>
            {[
              { key: "all", fr: "Tout voir", en: "All" },
              { key: "suv", fr: "SUV & 4x4 VIP", en: "VIP SUVs & 4x4" },
              { key: "berline", fr: "Berlines & Pick-up", en: "Sedans & Pickups" },
              { key: "interior", fr: "Intérieurs", en: "Interiors" },
            ].map((tab) => (
              <button
                key={tab.key}
                type="button"
                role="tab"
                aria-selected={filter === tab.key}
                className={`m3-gallery__tab ${filter === tab.key ? "is-active" : ""}`}
                onClick={() => { setFilter(tab.key); setLightboxIdx(null); }}
              >
                {isFr ? tab.fr : tab.en}
              </button>
            ))}
          </div>
        </div>

        <div className="m3-gallery__grid">
          {visible.map((item, idx) => (
            <button
              key={item.id}
              type="button"
              className="m3-gallery__card"
              onClick={() => openLightbox(idx)}
              aria-label={item.title}
            >
              <img src={item.src} alt={item.title} loading="lazy" />
              <div className="m3-gallery__overlay">
                <span>{item.title}</span>
                <i className="fa-solid fa-expand"></i>
              </div>
            </button>
          ))}
        </div>
      </div>

      {lightboxIdx !== null && visible[lightboxIdx] && (
        <div className="m3-gallery__lightbox" role="dialog" aria-modal="true" onClick={closeLightbox}>
          <button type="button" className="m3-gallery__lb-close" onClick={closeLightbox} aria-label={isFr ? "Fermer" : "Close"}>
            &times;
          </button>
          <button
            type="button"
            className="m3-gallery__lb-nav is-prev"
            onClick={(e) => { e.stopPropagation(); stepLightbox(-1); }}
            aria-label={isFr ? "Précédent" : "Previous"}
          >
            <i className="fa-solid fa-chevron-left"></i>
          </button>
          <div className="m3-gallery__lb-content" onClick={(e) => e.stopPropagation()}>
            <img src={visible[lightboxIdx].src} alt={visible[lightboxIdx].title} />
            <div className="m3-gallery__lb-caption">
              {visible[lightboxIdx].title} ({lightboxIdx + 1} / {visible.length})
            </div>
          </div>
          <button
            type="button"
            className="m3-gallery__lb-nav is-next"
            onClick={(e) => { e.stopPropagation(); stepLightbox(1); }}
            aria-label={isFr ? "Suivant" : "Next"}
          >
            <i className="fa-solid fa-chevron-right"></i>
          </button>
        </div>
      )}
    </section>
  );
}

export default GallerySection;
