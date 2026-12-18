import React, { useEffect, useRef, useState } from 'react';
import { ImageOff } from 'lucide-react';
import { feedbackApi, mediaApi } from '../services/api';
import {
  getInitialPrivateMediaSrc,
  isCurrentRefreshGeneration,
  isPrivateCanonicalMediaUrl,
  refreshPrivateMediaOnce,
} from '../utils/privateMediaRefresh';

interface PrivateMediaImageProps {
  photoId?: number;
  photoUrl: string;
  signedUrl?: string | null;
  alt: string;
  className?: string;
}

export const PrivateMediaImage: React.FC<PrivateMediaImageProps> = ({
  photoId,
  photoUrl,
  signedUrl,
  alt,
  className = 'w-16 h-16 rounded-xl object-cover border border-zinc-700',
}) => {
  const initialSrc = getInitialPrivateMediaSrc(photoUrl, signedUrl);
  const [activeSrc, setActiveSrc] = useState<string | null>(initialSrc);
  const [hasFailed, setHasFailed] = useState<boolean>(false);
  const retriedRef = useRef<boolean>(false);
  const requestGenRef = useRef<number>(0);
  const cacheKey = photoId ? `photo:${photoId}` : `url:${photoUrl}`;

  const fetchFreshSignedUrl = async (): Promise<string | null> => {
    if (photoId) {
      const res = await feedbackApi.getPhotoDeliveryUrl(photoId);
      return res?.signed_url || null;
    }
    const res = await mediaApi.presign(photoUrl);
    return res?.signed_url || null;
  };

  useEffect(() => {
    const gen = ++requestGenRef.current;
    retriedRef.current = false;
    setHasFailed(false);

    const nextInitial = getInitialPrivateMediaSrc(photoUrl, signedUrl);
    setActiveSrc(nextInitial);

    if (!nextInitial && isPrivateCanonicalMediaUrl(photoUrl)) {
      refreshPrivateMediaOnce({
        cacheKey,
        hasRetried: false,
        fetcher: fetchFreshSignedUrl,
      }).then((res) => {
        if (!isCurrentRefreshGeneration(requestGenRef.current, gen)) return;
        retriedRef.current = res.retried;
        if (res.failed || !res.url) {
          setHasFailed(true);
          setActiveSrc(null);
        } else {
          setActiveSrc(res.url);
        }
      });
    }

    return () => {
      // Invalidate both mount fetches and any in-flight onError refresh on prop change or unmount.
      requestGenRef.current += 1;
    };
  }, [photoId, photoUrl, signedUrl, cacheKey]);

  const handleImageError = async () => {
    if (retriedRef.current) {
      setHasFailed(true);
      setActiveSrc(null);
      return;
    }
    retriedRef.current = true;
    const gen = requestGenRef.current;

    const result = await refreshPrivateMediaOnce({
      cacheKey,
      failedUrl: activeSrc,
      hasRetried: false,
      fetcher: fetchFreshSignedUrl,
    });

    if (!isCurrentRefreshGeneration(requestGenRef.current, gen)) {
      return;
    }

    if (result.failed || !result.url) {
      setHasFailed(true);
      setActiveSrc(null);
      return;
    }
    setActiveSrc(result.url);
  };

  if (hasFailed || !activeSrc) {
    return (
      <div
        role="img"
        aria-label={alt}
        className={`${className} flex flex-col items-center justify-center bg-zinc-900 text-zinc-500 text-[9px] text-center p-1`}
      >
        <ImageOff className="w-4 h-4 mb-0.5 text-zinc-600" />
        <span>Unavailable</span>
      </div>
    );
  }

  return (
    <img
      src={activeSrc}
      alt={alt}
      onError={handleImageError}
      className={className}
    />
  );
};
