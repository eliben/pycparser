#include <fenv.h>
#include <inttypes.h>
#include <limits.h>
#include <math.h>
#include <wctype.h>

/* Code like Lua's luaconf.h checks these in the preprocessor. */
#if !defined(LLONG_MAX) || ULLONG_MAX <= LLONG_MAX || LLONG_MIN >= 0
#error "long long limits"
#endif
#if CHAR_BIT != 8 || MB_LEN_MAX < 1
#error "char limits"
#endif

float_t f(double_t x);

int main(void)
{
  fenv_t env;
  fexcept_t flags;
  imaxdiv_t d = imaxdiv(7, 2);
  wctype_t digit = wctype("digit");
  wctrans_t lower = wctrans("tolower");

  feholdexcept(&env);
  fegetexceptflag(&flags, FE_ALL_EXCEPT);
  return 0;
}
