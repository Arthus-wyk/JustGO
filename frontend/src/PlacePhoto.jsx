import React, { useState } from "react";
import { BedDouble, Landmark, MapPin, Utensils } from "lucide-react";
import { apiUrl } from "./apiUrl";

const photoCategories = new Set(["attraction", "food", "hotel", "hotel_anchor", "hotel_arrival"]);

function categoryTone(category) {
  if (category === "food") return { tone: "food", Icon: Utensils };
  if (category === "hotel" || category === "hotel_anchor" || category === "hotel_arrival") {
    return { tone: "hotel", Icon: BedDouble };
  }
  if (category === "attraction") return { tone: "attraction", Icon: Landmark };
  return { tone: "default", Icon: MapPin };
}

export default function PlacePhoto({ item, mapPin = false }) {
  if (!mapPin && !photoCategories.has(item.category)) return null;
  const poiId = item.place?.place_id;
  const name = item.place?.name || item.hotel_name || item.title;
  return <PlacePhotoTile key={poiId} poiId={poiId} name={name} category={item.category} />;
}

function PlacePhotoTile({ poiId, name, category }) {
  const [failed, setFailed] = useState(false);
  const { tone, Icon } = categoryTone(category);
  if (!poiId || failed) {
    return (
      <div className={`place-photo place-photo-placeholder is-${tone}`} aria-hidden="true">
        <Icon className="place-photo-icon" size={18} strokeWidth={1.6} aria-hidden="true" />
        <span>{name}</span>
      </div>
    );
  }
  return (
    <img
      className="place-photo"
      src={apiUrl(`/api/maps/place-photos/${encodeURIComponent(poiId)}`)}
      alt={`${name}的照片`}
      loading="lazy"
      decoding="async"
      draggable={false}
      onError={() => setFailed(true)}
    />
  );
}
