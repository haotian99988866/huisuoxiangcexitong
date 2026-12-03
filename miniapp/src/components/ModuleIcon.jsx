const paths = {
  venue: ['m3 10 9-7 9 7', 'M5 9v11h14V9', 'M9 20v-7h6v7'],
  mingxi: ['M12 3c1.5 3 4 4 6 4 0 4-2.5 7-6 9-3.5-2-6-5-6-9 2 0 4.5-1 6-4Z', 'M6 12c-2 0-3.5 1.5-3.5 4 0 3 3.5 5 9.5 5s9.5-2 9.5-5c0-2.5-1.5-4-3.5-4', 'M8 10h.01M16 10h.01'],
  dalang: ['M3 7c2.5-2 4.5-2 7 0s4.5 2 7 0 4.5-2 5 0', 'M2 12c3-2 5-2 8 0s5 2 8 0 4-2 4-2', 'M3 17c3-2 5-2 8 0s5 2 8 0'],
  wuxiang: ['M5 10c0-4 3-7 7-7s7 3 7 7v7c0 2-1.5 4-3.5 4H16v-5h-2v5H8.5C6.5 21 5 19 5 17v-7Z', 'M5 11H2l2-4M19 11h3l-2-4', 'M9 8h.01M15 8h.01'],
  dihao: ['m3 8 4 4 5-8 5 8 4-4-2 11H5L3 8Z', 'M5 19h14', 'M9 15h6'],
  delivery: ['M3 6h10v11H3Z', 'M13 10h4l4 4v3h-8', 'M7 20a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z', 'M17 20a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z'],
  movies: ['M3 8h18v12H3Z', 'm3 8 17-5 1 5', 'm7 7-2-2m7 0-2-2m7 1-2-2', 'm10 12 5 3-5 3Z'],
  shortDramas: ['M7 3h10v18H7Z', 'M10 6h4', 'm10 10 5 2-5 2Z', 'M11 18h2'],
  adultVideos: ['m12 3 8 3v6c0 5-4 8-8 10-4-2-8-5-8-10V6l8-3Z', 'm8 11 2-1v6', 'M17 11.5a1.5 1.5 0 1 0-3 0 1.5 1.5 0 0 0 3 0Z', 'M17 15a1.5 1.5 0 1 0-3 0 1.5 1.5 0 0 0 3 0Z'],
  modelPhotos: ['M3 7h4l2-3h6l2 3h4v13H3Z', 'M16 13a4 4 0 1 0-8 0 4 4 0 0 0 8 0Z'],
  music: ['M9 17V5l11-2v12', 'M9 8l11-2', 'M6 21a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z', 'M17 19a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z'],
  hotels: ['M3 7v14M21 12v9M3 17h18', 'M3 12h18v5H3Z', 'M6 12V9h5v3', 'M11 12V9h7a3 3 0 0 1 3 3'],
  villas: ['m2 10 7-6 7 6', 'M4 9v12h10V9', 'M7 21v-6h4v6', 'm19 11-3 6h6l-3-6Z', 'M19 17v4'],
  apartments: ['M5 21V3h14v18', 'M3 21h18', 'M8 7h2M14 7h2M8 11h2M14 11h2M8 15h2M14 15h2', 'M10 21v-3h4v3'],
  rentals: ['m5 10 2-5h10l2 5', 'M3 10h18v8H3Z', 'M5 18v3M19 18v3', 'M6 14h2M16 14h2'],
  news: ['M4 3h16v18H5a3 3 0 0 1-3-3V8h2', 'M4 8v10a1 1 0 0 0 2 0V3', 'M9 7h7M9 11h7M9 15h3M15 15h1'],
  announcements: ['M4 9h5l10-5v16L9 15H4Z', 'm6 15 2 6h3l-2-6', 'M22 9v6'],
  subscriptions: ['M5 17h14l-2-3V9a5 5 0 0 0-10 0v5l-2 3Z', 'M10 20h4'],
  recharge: ['M3 5h18v14H3Z', 'M3 9h18', 'M7 15h4'],
  membership: ['m12 3 3 6 7 1-5 5 1 7-6-3-6 3 1-7-5-5 7-1Z'],
  personal: ['M16 7a4 4 0 1 0-8 0 4 4 0 0 0 8 0Z', 'M4 21v-2a8 8 0 0 1 16 0v2'],
  contact: ['M21 11a9 9 0 0 1-9 9H4l-2 2V11a9 9 0 1 1 19 0Z', 'M7 11h.01M12 11h.01M17 11h.01'],
  waiting: ['M6 3h12M6 21h12', 'M7 3v4l5 5-5 5v4M17 3v4l-5 5 5 5v4'],
  daylight: ['M16 12a4 4 0 1 0-8 0 4 4 0 0 0 8 0Z', 'M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.5 1.5M17.5 17.5 19 19M5 19l1.5-1.5M17.5 6.5 19 5'],
  search: ['M17 10a7 7 0 1 0-14 0 7 7 0 0 0 14 0Z', 'm15 15 6 6'],
  photo: ['M3 4h18v16H3Z', 'm3 16 5-5 4 4 3-3 6 6', 'M16 8h.01'],
  clock: ['M21 12a9 9 0 1 0-18 0 9 9 0 0 0 18 0Z', 'M12 7v5l3 2'],
  location: ['M20 10c0 6-8 12-8 12S4 16 4 10a8 8 0 1 1 16 0Z', 'M15 10a3 3 0 1 0-6 0 3 3 0 0 0 6 0Z'],
  phone: ['M5 3h4l2 5-3 2a15 15 0 0 0 6 6l2-3 5 2v4q0 3-3 2C9 20 4 15 3 6q-1-3 2-3Z'],
  services: ['M12 3v3', 'M12 18v3', 'M3 12h3', 'M18 12h3', 'm5.6 5.6 2.1 2.1', 'm16.3 16.3 2.1 2.1', 'm18.4 5.6-2.1 2.1', 'm7.7 16.3-2.1 2.1', 'M16 12a4 4 0 1 0-8 0 4 4 0 0 0 8 0Z'],
}

export default function ModuleIcon({ name }) {
  return <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
    {(paths[name] || ['M4 4h16v16H4Z']).map((path, index) => <path key={index} d={path} />)}
  </svg>
}
