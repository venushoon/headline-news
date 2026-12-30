// 사진이 아직 내려받는 중이면 잠시(최대 3초) 기다렸다가 인쇄한다
export const printWhenReady = async (imageSelector) => {
  const img = document.querySelector(imageSelector);
  if (img && !img.complete) {
    await Promise.race([
      new Promise((resolve) => {
        img.addEventListener('load', resolve, { once: true });
        img.addEventListener('error', resolve, { once: true });
      }),
      new Promise((resolve) => setTimeout(resolve, 3000)),
    ]);
  }
  window.print();
};
