import React, { useState } from "react";
import { BedDouble, Landmark, MapPin, Utensils } from "lucide-react";
import { apiUrl } from "./apiUrl";

const photoCategories = new Set(["attraction", "food", "hotel", "hotel_anchor", "hotel_arrival"]);

function categoryTone(category) {
  // 占位图按 POI 类别选择图标，让暂无图片的卡片仍可辨认。
  if (category === "food") return { tone: "food", Icon: Utensils };
  if (category === "hotel" || category === "hotel_anchor" || category === "hotel_arrival") {
    return { tone: "hotel", Icon: BedDouble };
  }
  if (category === "attraction") return { tone: "attraction", Icon: Landmark };
  return { tone: "default", Icon: MapPin };
}

export default function PlacePhoto({ item, mapPin = false }) {
  // 优先让服务端按 POI 查最新补图，保留行程里持久化的高德链接作为降级路径。
  if (!mapPin && !photoCategories.has(item.category)) return null;
  const poiId = item.place?.place_id;
  const name = item.place?.name || item.hotel_name || item.title;
  const fallbackUrl = item.place?.amap_photo_url;
  return <PlacePhotoTile key={`${poiId || ""}:${fallbackUrl || ""}`} poiId={poiId} fallbackUrl={fallbackUrl} name={name} category={item.category} />;
}

function PlacePhotoTile({ poiId, fallbackUrl, name, category }) {
  // 服务端不可用时只尝试一次已保存的高德图片，再失败就显示占位图。
  const [attempt, setAttempt] = useState(0);
  const { tone, Icon } = categoryTone(category);
  const src = attempt === 0 && poiId ? apiUrl(`/api/maps/place-photos/${encodeURIComponent(poiId)}`) :
    attempt <= (poiId ? 1 : 0) ? fallbackUrl : null;
  if (!src) {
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
      src={src}
      referrerPolicy="no-referrer"
      alt={`${name}的照片`}
      loading="lazy"
      decoding="async"
      draggable={false}
      onError={() => setAttempt(value => value + 1)}
    />
  );
}
