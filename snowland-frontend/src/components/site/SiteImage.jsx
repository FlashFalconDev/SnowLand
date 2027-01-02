import React, { useState } from 'react';

function ImageAttempt({ as: Image = 'img', fallback, fallbackLabel, ...imageProps }) {
  const [failed, setFailed] = useState(false);
  if (!imageProps.src || failed) {
    return fallback ?? (
      <div
        role="img"
        aria-label={imageProps.alt || fallbackLabel}
        className={`${imageProps.className || ''} flex items-center justify-center bg-[#eef3f8] px-3 text-center text-sm text-[#475569]`}
      >
        {fallbackLabel}
      </div>
    );
  }
  return <Image {...imageProps} onError={() => setFailed(true)} />;
}

export default function SiteImage(props) {
  return <ImageAttempt key={props.src} {...props} />;
}
